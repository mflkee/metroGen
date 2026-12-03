from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.responses import HTMLResponse

from app.api.deps import get_db, get_http_client, get_semaphore
from app.api.routes._protocol_jobs import (
    _create_generation_job,
    _snapshot_generation_job,
    _update_generation_job,
)
from app.core.config import settings
from app.db.repositories import RegistryRepository
from app.db.session import get_sessionmaker
from app.schemas.protocol import (
    GenerationJobAcceptedRead,
    GenerationJobRead,
    GenerationResultRead,
    ProtocolContextItem,
    ProtocolContextListOut,
)
from app.services.arshin_client import (
    fetch_vri_details,
    fetch_vri_id_by_certificate,
)
from app.services.auxiliary_registry import resolve_auxiliary
from app.services.etalon_registry import resolve_etalons
from app.services.html_renderer import render_protocol_html
from app.services.pdf import html_to_pdf_bytes, pdf_generation_available
from app.services.protocol_builder import (
    _auxiliary_pairs_from_row,
    build_protocol_context,
    extract_requested_etalon_reg_numbers,
    make_protocol_number,
    suggest_filename,
)
from app.services.registry_ingest import ingest_registry_rows
from app.services.templates import TEMPLATES
from app.utils.excel import (
    extract_certificate_number,
    read_rows_as_dicts,
    read_rows_with_required_headers,
)
from app.utils.normalization import normalize_serial
from app.utils.paths import get_named_exports_dir, get_output_dir, sanitize_filename
from app.utils.time import msk_now, msk_today

router = APIRouter(prefix="/api/v1/protocols", tags=["protocols"])

_RETRYABLE_CONTEXT_ERROR_MARKERS: tuple[str, ...] = (
    "retryable status",
    "transport error",
    "timeout",
)
_CONTEXT_RETRY_ATTEMPTS = max(0, int(settings.PROTOCOL_RETRY_ATTEMPTS))
_CONTEXT_RETRY_DELAY_SECONDS = max(0.0, float(settings.PROTOCOL_RETRY_DELAY))
_PDF_UNAVAILABLE_DETAIL = "PDF generation is unavailable (Playwright browser is not installed)"


async def _ensure_pdf_generation_available() -> None:
    if await pdf_generation_available():
        return
    raise HTTPException(status_code=500, detail=_PDF_UNAVAILABLE_DETAIL)


def _build_http_client() -> httpx.AsyncClient:
    timeout = httpx.Timeout(
        timeout=settings.ARSHIN_TIMEOUT,
        connect=settings.ARSHIN_TIMEOUT,
        read=settings.ARSHIN_TIMEOUT,
        write=settings.ARSHIN_TIMEOUT,
        pool=settings.ARSHIN_TIMEOUT,
    )
    limits = httpx.Limits(
        max_connections=settings.ARSHIN_CONCURRENCY * 2,
        max_keepalive_connections=settings.ARSHIN_CONCURRENCY,
    )
    return httpx.AsyncClient(
        headers={"User-Agent": settings.USER_AGENT},
        timeout=timeout,
        limits=limits,
    )


def _normalize_instrument_kind(value: str) -> str:
    normalized = str(value or "").strip().lower()
    if normalized not in _INSTRUMENT_META:
        raise HTTPException(status_code=400, detail="unknown instrument kind")
    return normalized


def _make_worker_session_factory(
    session: AsyncSession,
) -> async_sessionmaker[AsyncSession]:
    bind = session.bind
    if bind is None:
        raise RuntimeError("database session is not bound to an engine")
    return async_sessionmaker(bind=bind, class_=AsyncSession, expire_on_commit=False)


def _parse_date_value(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _extract_equipment_label_from_sources(
    *sources: Mapping[str, Any] | None,
) -> str:
    for source in sources:
        if not source:
            continue
        if not isinstance(source, Mapping):
            source = dict(source)  # type: ignore[assignment]
        for key in ("Наименование СИ", "Тип СИ", "ТипСИ", "Тип"):
            value = source.get(key)
            if value is None:
                continue
            text = str(value).strip()
            if text:
                return text
    return ""


SERIAL_SOURCE_KEYS: tuple[str, ...] = (
    "Заводской номер",
    "Заводской №",
    "Заводской №/ Буквенно-цифровое обозначение",
    "Заводской №/Буквенно-цифровое обозначение",
    "Заводской № / Буквенно-цифровое обозначение",
    "Серийный номер",
)

VERIFIER_SOURCE_KEYS: tuple[str, ...] = (
    "Поверитель",
    "Поверитель СИ",
    "ФИО поверителя",
    "verifier",
    "worker",
)

PROTOCOL_SOURCE_KEYS: tuple[str, ...] = (
    "номер_протокола",
    "номер протокола",
    "№ протокола",
    "№протокола",
    "№ проток.",
    "номер прот.",
)

RANGE_TEXT_KEYS: tuple[str, ...] = (
    "Прочие сведения",
    "Диапазон",
    "Диапазон измерений",
    "Пределы измерений",
    "Предел измерений",
)

RANGE_MIN_KEYS: tuple[str, ...] = (
    "НПИ",
    "Нижний предел",
    "Нижний предел измерений",
    "Мин",
    "min",
    "минимум",
)

RANGE_MAX_KEYS: tuple[str, ...] = (
    "ВПИ",
    "Верхний предел",
    "Верхний предел измерений",
    "Макс",
    "max",
    "максимум",
)

RANGE_UNIT_KEYS: tuple[str, ...] = (
    "Ед. изм.",
    "Ед.изм.",
    "Ед.изм",
    "Единица измерения",
    "units",
    "unit",
)


def _extract_month_from_filename(filename: str | None) -> str | None:
    result = _extract_year_month_from_filename(filename)
    if result and "-" in result:
        return result.split("-")[1]
    return result


def _extract_year_month_from_filename(filename: str | None) -> str | None:
    if not filename:
        return None
    stem = Path(filename).stem

    tokens = re.findall(r"\d+", stem)
    year: str | None = None
    month: str | None = None

    for token in tokens:
        if len(token) == 6:
            y, m = token[:4], token[4:6]
            if 1 <= int(m) <= 12:
                year, month = y, m
        elif len(token) == 8:
            y, m = token[:4], token[4:6]
            if 1 <= int(m) <= 12:
                year, month = y, m
        elif len(token) == 4 and 2020 <= int(token) <= 2040:
            year = token
        elif len(token) == 2:
            value = int(token)
            if 1 <= value <= 12:
                month = f"{value:02d}"

    if year and month:
        return f"{year}-{month}"
    if month:
        return month
    if year:
        return year
    return None


DB_SERIAL_KEYS: tuple[str, ...] = (
    "Заводской №/ Буквенно-цифровое обозначение",
    "Заводской номер",
    "Заводской №",
    "Серийный номер",
)


CONTEXT_SERIAL_KEYS: tuple[str, ...] = (
    "manufactureNum",
    "manufacture_num",
    "serial_number",
    "serial",
) + SERIAL_SOURCE_KEYS


def _context_serial(ctx: Mapping[str, Any]) -> str:
    for key in CONTEXT_SERIAL_KEYS:
        value = ctx.get(key) if isinstance(ctx, Mapping) else None
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def _context_mpi(ctx: Mapping[str, Any]) -> int | None:
    value = ctx.get("mpi_years") if isinstance(ctx, Mapping) else None
    if value is None:
        return None
    try:
        mpi = int(value)
    except (TypeError, ValueError):
        return None
    return mpi if mpi > 0 else None


def _determine_equipment_label(ctx: Mapping[str, Any], default: str) -> str:
    for key in (
        "equipment_label",
        "Наименование СИ",
        "Тип СИ",
        "ТипСИ",
        "device_info",
        "mitype_title",
    ):
        value = ctx.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return default


def _extract_year_month_from_context(ctx: Mapping[str, Any]) -> str:
    ver_date = _parse_date_value(ctx.get("verification_date") or ctx.get("Дата поверки"))
    if ver_date:
        return f"{ver_date.year}-{ver_date.month:02d}"
    return f"{msk_today().year}-{msk_today().month:02d}"


def _make_run_time() -> str:
    """Return current time string HH:MM for folder naming."""
    return msk_now().strftime("%H:%M")


def _resolve_run_month(
    forced_month: str | None, items: Sequence[ProtocolContextItem] | None
) -> str:
    if forced_month:
        if re.match(r"^\d{4}-\d{2}$", forced_month):
            return forced_month
        if re.match(r"^\d{2}$", forced_month):
            year = str(msk_today().year)
            if items:
                for item in items:
                    ctx = item.context or {}
                    if ctx:
                        ym = _extract_year_month_from_context(ctx)
                        if ym and "-" in ym:
                            year = ym.split("-")[0]
                            break
            return f"{year}-{forced_month}"
        return forced_month
    if items:
        for item in items:
            ctx = item.context or {}
            if ctx:
                return _extract_year_month_from_context(ctx)
    return f"{msk_today().year}-{msk_today().month:02d}"


def _exports_folder_label(
    ctx: Mapping[str, Any],
    default_equipment: str,
    *,
    forced_month: str | None = None,
    use_default_only: bool = False,
    label_override: str | None = None,
) -> str:
    equipment = label_override or (
        default_equipment
        if use_default_only
        else _determine_equipment_label(ctx, default_equipment)
    )
    ym = forced_month or _extract_year_month_from_context(ctx)
    run_time = _make_run_time()
    return f"{equipment} {ym} {run_time}".strip()


def _context_pdf_filename(ctx: Mapping[str, Any]) -> str:
    ver_date = _parse_date_value(ctx.get("verification_date") or ctx.get("Дата поверки"))
    date_part = ver_date.isoformat() if ver_date else "unknown-date"
    serial = _context_serial(ctx)
    mpi = _context_mpi(ctx)

    parts: list[str] = [date_part]
    if serial:
        parts.append(f"№ {serial}")
    if mpi:
        parts.append(f"(МПИ-{mpi})")

    name = " ".join(parts).strip() or "protocol"
    safe_name = sanitize_filename(name, default="protocol")
    if not safe_name.lower().endswith(".pdf"):
        safe_name = f"{safe_name}.pdf"
    return safe_name


def _mark_failed_context(ctx: Mapping[str, Any]) -> dict[str, Any]:
    payload = dict(ctx)
    payload["verification_failed"] = True
    payload["hide_results_table"] = True
    payload["conclusion_text"] = "не годен"
    payload["table_rows"] = []
    return payload


def _registry_entry_sort_key(entry: Mapping[str, Any]) -> tuple:
    ver_date = entry.get("verification_date") or date.min
    loaded_at = entry.get("loaded_at") or datetime.min
    row_index = entry.get("row_index") or 0
    return (ver_date, loaded_at, row_index)


def _serialize_registry_entry(entry: Any) -> dict[str, Any]:
    payload = dict(getattr(entry, "payload", {}) or {})
    document_no = getattr(entry, "document_no", None)
    protocol_no = getattr(entry, "protocol_no", None)
    if document_no and not payload.get("Документ"):
        payload["Документ"] = document_no
    if protocol_no and not payload.get("номер_протокола"):
        payload["номер_протокола"] = protocol_no

    return {
        "payload": payload,
        "verification_date": getattr(entry, "verification_date", None),
        "valid_to": getattr(entry, "valid_to", None),
        "source_file": getattr(entry, "source_file", None),
        "row_index": getattr(entry, "row_index", None),
        "loaded_at": getattr(entry, "loaded_at", None),
    }


def _entries_to_index(entries: Mapping[str, list[Any]]) -> dict[str, list[dict[str, Any]]]:
    index: dict[str, list[dict[str, Any]]] = {}
    for serial, records in entries.items():
        if not records:
            continue
        serialized = [_serialize_registry_entry(entry) for entry in records if entry]
        if not serialized:
            continue
        serialized.sort(key=_registry_entry_sort_key, reverse=True)
        index[serial] = serialized
    return index


def _row_verification_date(row: Mapping[str, Any]) -> date | None:
    for key in ("Дата поверки", "verification_date", "verificationDate"):
        value = row.get(key)
        parsed = _parse_date_value(value)
        if parsed:
            return parsed
    return None


def _select_registry_entry(
    entries: Sequence[Mapping[str, Any]] | None, desired_date: date | None
) -> Mapping[str, Any] | None:
    if not entries:
        return None

    if desired_date:
        for entry in entries:
            entry_date = entry.get("verification_date")
            if isinstance(entry_date, date) and entry_date == desired_date:
                return entry

        for entry in entries:
            entry_date = entry.get("verification_date")
            if (
                isinstance(entry_date, date)
                and entry_date.year == desired_date.year
                and entry_date.month == desired_date.month
            ):
                return entry

    return entries[0]


def _extract_first_value(row: Mapping[str, Any], keys: Iterable[str]) -> str:
    if not isinstance(row, Mapping):
        row = dict(row)

    def _normalize_key(value: str) -> str:
        text = str(value).replace("\xa0", " ").replace("_", " ")
        text = re.sub(r"\s+", " ", text).strip().lower()
        return text

    normalized: dict[str, Any] = {}
    for raw_key, value in row.items():
        if not isinstance(raw_key, str):
            continue
        if value is None:
            continue
        normalized[_normalize_key(raw_key)] = value

    for candidate in keys:
        value = normalized.get(_normalize_key(candidate))
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def _extract_protocol_number(row: Mapping[str, Any]) -> str:
    protocol_number = _extract_first_value(row, PROTOCOL_SOURCE_KEYS)
    if protocol_number:
        return protocol_number

    if not isinstance(row, Mapping):
        row = dict(row)

    for raw_key, value in row.items():
        if not isinstance(raw_key, str):
            continue
        if value is None:
            continue
        normalized = re.sub(r"\s+", " ", raw_key.replace("\xa0", " ")).strip().lower()
        if "протокол" not in normalized:
            continue
        text = str(value).strip()
        if text:
            return text

    return ""


def _merge_range_from_db(row_data: dict[str, Any], db_row: Mapping[str, Any]) -> None:
    if _extract_first_value(row_data, RANGE_TEXT_KEYS):
        return

    text_range = _extract_first_value(db_row, RANGE_TEXT_KEYS)
    if text_range:
        row_data["Прочие сведения"] = text_range
        return

    range_min = _extract_first_value(db_row, RANGE_MIN_KEYS)
    range_max = _extract_first_value(db_row, RANGE_MAX_KEYS)
    if range_min is None or range_max is None:
        return
    range_unit = _extract_first_value(db_row, RANGE_UNIT_KEYS)
    unit_text = f" {range_unit}" if range_unit not in (None, "") else ""
    row_data["Прочие сведения"] = f"{range_min} - {range_max}{unit_text}".strip()


async def _build_contexts_concurrently(
    rows: Sequence[dict[str, Any]],
    worker: Callable[[dict[str, Any]], Awaitable[ProtocolContextItem]],
    *,
    label: str,
) -> list[ProtocolContextItem]:
    total = len(rows)
    if total == 0:
        return []

    concurrency = max(1, int(settings.PROTOCOL_BUILD_CONCURRENCY))
    sem = asyncio.Semaphore(concurrency)
    lock = asyncio.Lock()
    completed = 0
    progress_every = max(total // 10, 1)
    started = time.perf_counter()

    logger.info(f"{label}: starting context build for {total} rows (concurrency={concurrency})")

    def _log_context_error(idx: int, row: Mapping[str, Any], item: ProtocolContextItem) -> None:
        if not item.error and item.context:
            return
        serial = _extract_first_value(row, SERIAL_SOURCE_KEYS)
        cert_hint = extract_certificate_number(row)
        logger.warning(
            f"{label}: context error row={idx}/{total} serial={serial or '-'} "
            f"certificate={item.certificate or cert_hint or '-'} "
            f"reason={item.error or 'empty context'}"
        )

    def _log_context_warning(idx: int, row: Mapping[str, Any], item: ProtocolContextItem) -> None:
        ctx = item.context or {}
        warning = (
            ctx.get("_table_rows_warning")
            or ctx.get("_methodology_points_warning")
            or ctx.get("_methodology_override_warning")
        )
        if not warning:
            return
        serial = _extract_first_value(row, SERIAL_SOURCE_KEYS)
        cert_hint = extract_certificate_number(row)
        logger.warning(
            f"{label}: {warning} row={idx}/{total} serial={serial or '-'} "
            f"certificate={item.certificate or cert_hint or '-'}"
        )

    async def run(row: dict[str, Any], idx: int) -> ProtocolContextItem:
        nonlocal completed
        async with sem:
            result = await worker(row)

        log_now = False
        current = 0
        async with lock:
            completed += 1
            current = completed
            if current == total or current % progress_every == 0:
                log_now = True
        if log_now:
            logger.info(
                f"{label}: prepared {current}/{total} contexts "
                f"({time.perf_counter() - started:.2f}s elapsed)"
            )
        _log_context_error(idx, row, result)
        _log_context_warning(idx, row, result)
        return result

    return await asyncio.gather(*(run(row, idx) for idx, row in enumerate(rows, start=1)))


def _is_retryable_context_error(error: str | None) -> bool:
    if not error:
        return False
    lowered = error.lower()
    return any(marker in lowered for marker in _RETRYABLE_CONTEXT_ERROR_MARKERS)


async def _retry_context_rows(
    rows: Sequence[dict[str, Any]],
    items: list[ProtocolContextItem],
    worker: Callable[[dict[str, Any]], Awaitable[ProtocolContextItem]],
    *,
    label: str,
    attempts: int = _CONTEXT_RETRY_ATTEMPTS,
    delay: float = _CONTEXT_RETRY_DELAY_SECONDS,
) -> list[ProtocolContextItem]:
    if attempts <= 0:
        return items

    attempt = 0
    while attempt < attempts:
        retry_indexes = [
            idx for idx, item in enumerate(items) if _is_retryable_context_error(item.error)
        ]
        if not retry_indexes:
            break
        attempt += 1
        delay_current = delay * attempt
        logger.warning(
            f"{label}: retrying {len(retry_indexes)} rows due to retryable errors "
            f"(attempt {attempt}/{attempts}, per-row delay {delay_current:.1f}s)"
        )
        for idx in retry_indexes:
            if delay_current > 0:
                await asyncio.sleep(delay_current)
            items[idx] = await worker(rows[idx])
    return items


async def _build_context_from_db(
    row: Mapping[str, Any],
    *,
    db_index: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    db_entries: Sequence[Mapping[str, Any]] | None = None,
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    session_factory: async_sessionmaker[AsyncSession],
    strict_certificate_match: bool = False,
    instrument_kind: str | None = None,
) -> ProtocolContextItem:
    row_data = dict(row)
    filename = suggest_filename(row_data)

    serial_value = _extract_first_value(row_data, SERIAL_SOURCE_KEYS)
    serial_key = normalize_serial(serial_value)
    if not serial_key:
        return ProtocolContextItem(
            certificate="",
            vri_id="",
            filename=filename,
            context={},
            raw_details={},
            error="serial number is empty",
        )

    candidates = list(db_entries or [])
    if not candidates and db_index is not None:
        candidates = list(db_index.get(serial_key) or [])

    selected_entry = _select_registry_entry(candidates, _row_verification_date(row_data))
    if not selected_entry:
        return ProtocolContextItem(
            certificate="",
            vri_id="",
            filename=filename,
            context={},
            raw_details={},
            error="serial number not found in db",
        )

    db_row = dict(selected_entry.get("payload") or {})

    verifier_from_db = _extract_first_value(db_row, VERIFIER_SOURCE_KEYS)
    if verifier_from_db:
        row_data["Поверитель"] = verifier_from_db

    _merge_range_from_db(row_data, db_row)

    cert = str(db_row.get("Документ") or "").strip()
    if not cert:
        return ProtocolContextItem(
            certificate="",
            vri_id="",
            filename=filename,
            context={},
            raw_details={},
            error="certificate number missing in db",
        )

    protocol_number = _extract_protocol_number(db_row)
    if not protocol_number:
        return ProtocolContextItem(
            certificate=cert,
            vri_id="",
            filename=filename,
            context={},
            raw_details={},
            error="protocol number missing in db",
        )

    excel_cert = extract_certificate_number(row_data)
    if (
        strict_certificate_match
        and excel_cert
        and excel_cert.strip()
        and excel_cert.strip() != cert
    ):
        return ProtocolContextItem(
            certificate=excel_cert,
            vri_id="",
            filename=filename,
            context={},
            raw_details={},
            error="certificate mismatch between excel and db",
        )

    def _exc_text(exc: Exception) -> str:
        text = str(exc).strip()
        return text or exc.__class__.__name__

    try:
        vri_id = await fetch_vri_id_by_certificate(client, cert, sem=sem, use_cache=False)
        if not vri_id:
            return ProtocolContextItem(
                certificate=cert,
                vri_id="",
                filename=filename,
                context={},
                raw_details={},
                error="not found",
            )

        details = await fetch_vri_details(client, vri_id, sem=sem)
        if not details:
            return ProtocolContextItem(
                certificate=cert,
                vri_id="",
                filename=filename,
                context={},
                raw_details={},
                error="not found",
            )

        async with session_factory() as worker_session:
            # Эталоны: локальный справочник + ленивое обновление из Аршина.
            # Ни ошибка чтения, ни ошибка записи кэша не должны ломать генерацию.
            try:
                etalon_devices, et_certs = await resolve_etalons(
                    worker_session,
                    client,
                    requested_codes=extract_requested_etalon_reg_numbers(row_data),
                    details=details,
                    sem=sem,
                )
            except Exception as exc:
                logger.warning(
                    "Etalon registry resolution failed, using Arshin details instead: {}",
                    exc,
                )
                # Сессия могла остаться в «отравленном» состоянии после ошибки
                # flush — откатываем, иначе следующий запрос по этой же сессии
                # упадёт с "transaction has been rolled back ...".
                try:
                    await worker_session.rollback()
                except Exception:
                    pass
                etalon_devices, et_certs = [], []

            # Вспом. СИ: обновляем свидетельство из Аршина, если просрочено.
            try:
                aux_entries = await resolve_auxiliary(
                    worker_session,
                    client,
                    requested_pairs=_auxiliary_pairs_from_row(row_data),
                    details=details,
                    sem=sem,
                )
            except Exception as exc:
                logger.warning("Auxiliary registry resolution failed, using db values: {}", exc)
                try:
                    await worker_session.rollback()
                except Exception:
                    pass
                aux_entries = []
            if aux_entries:
                row_data["_resolved_auxiliary_instruments"] = aux_entries

            if etalon_devices or et_certs or aux_entries:
                try:
                    await worker_session.commit()
                except Exception as exc:
                    logger.warning("Failed to persist etalon cache: {}", exc)
                    try:
                        await worker_session.rollback()
                    except Exception:
                        pass

            if etalon_devices:
                row_data["_resolved_etalon_devices"] = etalon_devices
            if et_certs:
                row_data["_resolved_etalon_certs"] = et_certs
                row_data["_resolved_etalon_cert"] = et_certs[0]

            ctx = await build_protocol_context(
                row_data,
                details,
                client,
                session=worker_session,
                instrument_kind=instrument_kind,
            )
        if protocol_number:
            ctx["protocol_number"] = protocol_number
        equipment_label = _extract_equipment_label_from_sources(db_row, row_data)
        if equipment_label:
            ctx.setdefault("equipment_label", equipment_label)

        fname = suggest_filename(ctx) or filename

        return ProtocolContextItem(
            certificate=cert,
            vri_id=vri_id,
            filename=fname,
            context=ctx,
            raw_details=details,
            error=None,
        )
    except Exception as exc:
        return ProtocolContextItem(
            certificate=cert,
            vri_id="",
            filename=filename,
            context={},
            raw_details={},
            error=_exc_text(exc),
        )


async def _build_context_from_excel_row(
    row: Mapping[str, Any],
    *,
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    session_factory: async_sessionmaker[AsyncSession],
    instrument_kind: str | None = None,
) -> ProtocolContextItem:
    row_data = dict(row)
    cert = extract_certificate_number(row_data)
    filename = suggest_filename(row_data)

    if not cert:
        return ProtocolContextItem(
            certificate="",
            vri_id="",
            filename=filename,
            context={},
            raw_details={},
            error="certificate number is empty",
        )

    def _exc_text(exc: Exception) -> str:
        text = str(exc).strip()
        return text or exc.__class__.__name__

    try:
        vri_id = await fetch_vri_id_by_certificate(client, cert, sem=sem)
        if not vri_id:
            return ProtocolContextItem(
                certificate=cert,
                vri_id="",
                filename=filename,
                context={},
                raw_details={},
                error="not found",
            )

        details = await fetch_vri_details(client, vri_id, sem=sem)
        if not details:
            return ProtocolContextItem(
                certificate=cert,
                vri_id="",
                filename=filename,
                context={},
                raw_details={},
                error="not found",
            )

        async with session_factory() as worker_session:
            # Эталоны: локальный справочник + ленивое обновление из Аршина.
            # Ни ошибка чтения, ни ошибка записи кэша не должны ломать генерацию.
            try:
                etalon_devices, et_certs = await resolve_etalons(
                    worker_session,
                    client,
                    requested_codes=extract_requested_etalon_reg_numbers(row_data),
                    details=details,
                    sem=sem,
                )
            except Exception as exc:
                logger.warning(
                    "Etalon registry resolution failed, using Arshin details instead: {}",
                    exc,
                )
                # Сессия могла остаться в «отравленном» состоянии после ошибки
                # flush — откатываем, иначе следующий запрос по этой же сессии
                # упадёт с "transaction has been rolled back ...".
                try:
                    await worker_session.rollback()
                except Exception:
                    pass
                etalon_devices, et_certs = [], []

            # Вспом. СИ: обновляем свидетельство из Аршина, если просрочено.
            try:
                aux_entries = await resolve_auxiliary(
                    worker_session,
                    client,
                    requested_pairs=_auxiliary_pairs_from_row(row_data),
                    details=details,
                    sem=sem,
                )
            except Exception as exc:
                logger.warning("Auxiliary registry resolution failed, using db values: {}", exc)
                try:
                    await worker_session.rollback()
                except Exception:
                    pass
                aux_entries = []
            if aux_entries:
                row_data["_resolved_auxiliary_instruments"] = aux_entries

            if etalon_devices or et_certs or aux_entries:
                try:
                    await worker_session.commit()
                except Exception as exc:
                    logger.warning("Failed to persist etalon cache: {}", exc)
                    try:
                        await worker_session.rollback()
                    except Exception:
                        pass

            if etalon_devices:
                row_data["_resolved_etalon_devices"] = etalon_devices
            if et_certs:
                row_data["_resolved_etalon_certs"] = et_certs
                row_data["_resolved_etalon_cert"] = et_certs[0]

            ctx = await build_protocol_context(
                row_data,
                details,
                client,
                session=worker_session,
                instrument_kind=instrument_kind,
            )

        fname = suggest_filename(ctx) or filename
        return ProtocolContextItem(
            certificate=cert,
            vri_id=vri_id,
            filename=fname,
            context=ctx,
            raw_details=details,
            error=None,
        )
    except Exception as exc:
        return ProtocolContextItem(
            certificate=cert,
            vri_id="",
            filename=filename,
            context={},
            raw_details={},
            error=_exc_text(exc),
        )


async def _generate_pdf_files(
    *,
    label: str,
    source_sheet: str,
    instrument_label: str,
    instrument_data: bytes,
    instrument_filename: str | None,
    db_data: bytes | None,
    db_filename: str | None,
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    session: AsyncSession,
    strict_certificate_match: bool,
    default_equipment: str,
    label_override: str | None = None,
    retry_contexts: bool = False,
    mark_failed: bool = False,
    instrument_month_fallback: bool = False,
    job_id: str | None = None,
    channels_count: int = 0,
    template_override: str | None = None,
    instrument_kind: str | None = None,
) -> GenerationResultRead:
    await _ensure_pdf_generation_available()
    _update_generation_job(job_id, status="running", stage="preparation")

    overall_started = time.perf_counter()
    if not instrument_data:
        raise HTTPException(status_code=400, detail=f"empty {instrument_label} file")
    if db_filename is not None and not db_data:
        raise HTTPException(status_code=400, detail="empty db file")

    rows = read_rows_as_dicts(instrument_data)
    if channels_count > 0:
        for row in rows:
            row["channels_count"] = str(channels_count)
    if template_override:
        for row in rows:
            row["_template_override"] = template_override
    if not rows:
        result = GenerationResultRead()
        _update_generation_job(
            job_id,
            status="success",
            stage="completed",
            result=result,
            finished=True,
        )
        return result

    total_rows = len(rows)
    _update_generation_job(
        job_id,
        status="running",
        stage="upload",
        total_items=total_rows,
        processed_items=0,
        saved_count=0,
        failed_count=0,
    )
    logger.info(
        f"{label}: loaded {total_rows} {instrument_label} rows "
        f"(db_file={'yes' if db_filename else 'no'})"
    )

    if db_data is not None:
        db_rows = read_rows_with_required_headers(
            db_data,
            header_row=5,
            data_start_row=6,
            required_headers=DB_SERIAL_KEYS,
        )
        if not db_rows:
            raise HTTPException(status_code=400, detail="db file has no serial entries")

        logger.info(
            f"{label}: ingesting {len(db_rows)} registry rows from {db_filename or 'registry.xlsx'}"
        )
        ingest_started = time.perf_counter()
        await ingest_registry_rows(
            session,
            source_file=db_filename or "registry.xlsx",
            rows=db_rows,
            source_sheet=source_sheet,
        )
        logger.info(
            f"{label}: registry ingest finished ({time.perf_counter() - ingest_started:.2f}s)"
        )

    registry_repo = RegistryRepository(session)
    lookup_serials = {
        normalize_serial(_extract_first_value(row, SERIAL_SOURCE_KEYS)) for row in rows
    }
    registry_entries = await registry_repo.find_active_by_serials(lookup_serials)
    db_index = _entries_to_index(registry_entries)
    registry_matches = sum(len(value) for value in registry_entries.values())
    logger.info(
        f"{label}: registry index ready serials={len(lookup_serials)} entries={registry_matches}"
    )

    session_factory = _make_worker_session_factory(session)

    async def process_row(row: dict[str, Any]) -> ProtocolContextItem:
        serial = _extract_first_value(row, SERIAL_SOURCE_KEYS)
        normalized_serial = normalize_serial(serial)
        db_entries = db_index.get(normalized_serial or "")
        return await _build_context_from_db(
            row,
            db_entries=db_entries,
            client=client,
            sem=sem,
            session_factory=session_factory,
            strict_certificate_match=strict_certificate_match,
            instrument_kind=instrument_kind,
        )

    _update_generation_job(
        job_id,
        status="running",
        stage="contexts",
        total_items=total_rows,
        processed_items=0,
        saved_count=0,
        failed_count=0,
    )
    build_started = time.perf_counter()
    items = await _build_contexts_concurrently(rows, process_row, label=label)
    if retry_contexts:
        items = await _retry_context_rows(rows, items, process_row, label=label)
    build_elapsed = time.perf_counter() - build_started
    total_items = len(items)
    success_contexts = sum(1 for item in items if not item.error)
    logger.info(
        f"{label}: contexts ready success={success_contexts} "
        f"failed={total_items - success_contexts} "
        f"({build_elapsed:.2f}s)"
    )

    forced_month = _extract_year_month_from_filename(db_filename) if db_filename else None
    if not forced_month and instrument_month_fallback:
        forced_month = _extract_year_month_from_filename(instrument_filename)
    run_id = _make_run_time()
    pdf_unavailable = False
    saved: list[str] = []
    errors: list[dict[str, object]] = []

    run_month = _resolve_run_month(forced_month, items)
    folder_label = _exports_folder_label(
        {},
        default_equipment=default_equipment,
        forced_month=run_month,
        use_default_only=True,
        label_override=label_override,
    )
    exports_dir = get_named_exports_dir(folder_label)

    logger.info(
        f"{label}: starting export for {total_items} devices "
        f"(run_id={run_id} folder='{exports_dir.name}' month={run_month})"
    )
    _update_generation_job(
        job_id,
        status="running",
        stage="saving",
        total_items=total_items,
        processed_items=0,
        saved_count=0,
        failed_count=0,
    )

    for idx, (item, src_row) in enumerate(zip(items, rows), start=1):
        ctx = item.context or {}
        serial = _extract_first_value(src_row, SERIAL_SOURCE_KEYS)
        logger.info(
            f"{label}: processing row={idx}/{total_items} serial={serial or '-'} "
            f"certificate={item.certificate or '-'}"
        )

        if item.error or not ctx:
            errors.append(
                {
                    "row": idx,
                    "serial": serial,
                    "certificate": item.certificate,
                    "reason": item.error or "empty context",
                }
            )
            logger.warning(
                f"{label}: skipped serial={serial or '-'} row={idx} "
                f"reason={item.error or 'empty context'}"
            )
            _update_generation_job(
                job_id,
                stage="saving",
                total_items=total_items,
                processed_items=idx,
                saved_count=len(saved),
                failed_count=len(errors),
            )
            continue

        if not ctx.get("protocol_number"):
            ctx["protocol_number"] = make_protocol_number(
                ctx.get("verifier_name"),
                ctx.get("verification_date"),
                len(saved) + 1,
            )

        if mark_failed:
            ctx = _mark_failed_context(ctx)
            item.context = ctx

        ctx.setdefault("show_abs_error_summary", True)

        html = render_protocol_html(ctx)
        pdf_bytes = await html_to_pdf_bytes(html)
        if not pdf_bytes:
            pdf_unavailable = True
            errors.append(
                {
                    "row": idx,
                    "serial": serial,
                    "certificate": item.certificate,
                    "reason": "pdf generation unavailable",
                }
            )
            _update_generation_job(
                job_id,
                stage="saving",
                total_items=total_items,
                processed_items=idx,
                saved_count=len(saved),
                failed_count=len(errors),
            )
            continue

        base_name = _context_pdf_filename(ctx)
        path = _unique_output_path(exports_dir, base_name)
        path.write_bytes(pdf_bytes)
        saved.append(str(path))
        logger.info(f"{label}: saved serial={serial or '-'} path={path}")
        _update_generation_job(
            job_id,
            stage="saving",
            total_items=total_items,
            processed_items=idx,
            saved_count=len(saved),
            failed_count=len(errors),
        )

    if not saved and pdf_unavailable:
        raise HTTPException(status_code=500, detail=_PDF_UNAVAILABLE_DETAIL)

    failed_serials = [str(item.get("serial") or "-") for item in errors]
    if failed_serials:
        logger.warning(f"{label}: failed serials={', '.join(failed_serials)}")

    logger.info(
        f"{label} summary: total={total_items} success={len(saved)} failed={len(errors)} "
        f"pdf_unavailable={pdf_unavailable}"
    )
    total_elapsed = time.perf_counter() - overall_started
    logger.info(
        f"{label}: finished in {total_elapsed:.2f}s (files={len(saved)} errors={len(errors)})"
    )

    result = GenerationResultRead(
        files=saved,
        count=len(saved),
        errors=errors,
        run_id=run_id,
        export_folder=str(exports_dir),
        export_folder_name=exports_dir.name,
    )
    _update_generation_job(
        job_id,
        status="success",
        stage="completed",
        total_items=total_items,
        processed_items=total_items,
        saved_count=len(saved),
        failed_count=len(errors),
        result=result,
        finished=True,
    )
    return result


def _unique_output_path(directory: Path, base_name: str) -> Path:
    candidate = directory / base_name
    if not candidate.exists():
        return candidate

    stem = candidate.stem
    suffix = candidate.suffix
    counter = 1
    while True:
        alternative = directory / f"{stem}({counter}){suffix}"
        if not alternative.exists():
            return alternative
        counter += 1


@router.post("/context-by-excel", response_model=ProtocolContextListOut)
async def contexts_by_excel(
    file: UploadFile = File(...),
    instrument_kind: str | None = None,
    client: httpx.AsyncClient = Depends(get_http_client),
    sem: asyncio.Semaphore = Depends(get_semaphore),
    session: AsyncSession = Depends(get_db),
) -> ProtocolContextListOut:
    """Строит контексты протоколов на основе Excel.

    На входе Excel с шапкой; на выходе список элементов:
      - certificate, vri_id, filename
      - context (всё для шаблонов/генерации)
      - raw_details (сырой ответ /vri/{id})
    """
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="empty file")

    # 1) читаем строки как список словарей (ключи — из первой строки)
    rows = read_rows_as_dicts(data)
    if not rows:
        return ProtocolContextListOut(items=[])
    kind_param = (instrument_kind or "").strip().lower()
    if kind_param and kind_param not in _INSTRUMENT_META:
        raise HTTPException(status_code=400, detail="unknown instrument kind")
    session_factory = _make_worker_session_factory(session)

    async def process_row(row: dict[str, Any]) -> ProtocolContextItem:
        return await _build_context_from_excel_row(
            row,
            client=client,
            sem=sem,
            session_factory=session_factory,
            instrument_kind=kind_param or _detect_instrument_kind(row),
        )

    # Параллельная обработка строк Excel с общим семафором
    items: list[ProtocolContextItem] = await asyncio.gather(*(process_row(r) for r in rows))

    # Проставим номера протоколов последовательно по файлу: 1, 2, 3, ...
    for idx, it in enumerate(items, start=1):
        ctx = it.context or {}
        if ctx:
            pn = make_protocol_number(
                ctx.get("verifier_name"),
                ctx.get("verification_date"),
                idx,
            )
            ctx["protocol_number"] = pn
            it.context = ctx

    success_count = sum(1 for it in items if not it.error)
    total = len(items)
    errors_count = total - success_count
    logger.info(
        f"contexts_by_excel: processed={total} success={success_count} errors={errors_count}"
    )

    return ProtocolContextListOut(items=items)


_INSTRUMENT_META = {
    "manometers": {"source_sheet": "manometers", "strict_certificate_match": True},
    "pressure_sensors": {"source_sheet": "manometers", "strict_certificate_match": True},
    "controllers": {"source_sheet": "controllers", "strict_certificate_match": False},
    "thermometers": {"source_sheet": "thermometers", "strict_certificate_match": True},
    "level_meters": {"source_sheet": "level_meters", "strict_certificate_match": True},
}


def _detect_instrument_kind(row: Mapping[str, Any]) -> str:
    type_keys = (
        "Тип СИ",
        "Наименование СИ",
        "Тип",
        "Обозначение СИ",
    )
    text_parts: list[str] = []
    for key in type_keys:
        value = row.get(key)
        if not value:
            continue
        value_text = str(value).strip()
        if value_text:
            text_parts.append(value_text)
    combined = " ".join(text_parts).upper()
    if (
        "ТЕРМОПРЕОБРАЗ" in combined
        or "ТЕРМОМЕТР" in combined
        or "RTD" in combined
        or "TE" in combined
        or "71040" in combined
    ):
        return "thermometers"
    if (
        "43790-12" in combined
        or "КОНТРОЛЛЕР" in combined
        or "СГМ" in combined
        or "УВП" in combined
        or "МСКУ" in combined
        or "БСД" in combined
        or "SIMATIC" in combined
        or "ET200" in combined
        or "ЕТ200" in combined
        or "МК-574" in combined
        or "МК-576" in combined
        or "ПК 5000" in combined
        or "ПК 6000" in combined
        or "ВЫЧИСЛИТЕЛ" in combined
    ):
        return "controllers"
    if (
        "УРОВНЕМЕР" in combined
        or "УРОВН" in combined
        or "LEVEL" in combined
        or "FMP" in combined
        or "VEGA" in combined
        or "PROSONIC" in combined
        or "INSOL" in combined
        or "ПМП" in combined
    ):
        return "level_meters"
    return "manometers"


async def _run_generation_job(
    *,
    job_id: str,
    instrument_kind: str,
    failed_mode: bool,
    instrument_data: bytes,
    instrument_filename: str | None,
    db_data: bytes | None,
    db_filename: str | None,
    channels_count: int = 0,
    template_override: str | None = None,
) -> None:
    try:
        session_factory = get_sessionmaker()
        sem = get_semaphore()
        async with _build_http_client() as client:
            async with session_factory() as session:
                if instrument_kind == "controllers":
                    await _generate_pdf_files(
                        label="controllers_pdf_files",
                        source_sheet="controllers",
                        instrument_label="controllers",
                        instrument_data=instrument_data,
                        instrument_filename=instrument_filename,
                        db_data=db_data,
                        db_filename=db_filename,
                        client=client,
                        sem=sem,
                        session=session,
                        strict_certificate_match=False,
                        default_equipment="Контроллеры",
                        instrument_month_fallback=True,
                        job_id=job_id,
                        template_override=template_override,
                        channels_count=channels_count,
                        instrument_kind="controllers",
                    )
                elif instrument_kind == "pressure_sensors":
                    await _generate_pdf_files(
                        label="pressure_sensors_pdf_files",
                        source_sheet="manometers",
                        instrument_label="manometers",
                        instrument_data=instrument_data,
                        instrument_filename=instrument_filename,
                        db_data=db_data,
                        db_filename=db_filename,
                        client=client,
                        sem=sem,
                        session=session,
                        strict_certificate_match=True,
                        default_equipment="Датчики давления",
                        label_override="Датчики давления",
                        retry_contexts=True,
                        job_id=job_id,
                        template_override=template_override,
                        instrument_kind="pressure_sensors",
                    )
                elif instrument_kind == "thermometers":
                    await _generate_pdf_files(
                        label="thermometers_pdf_files",
                        source_sheet="thermometers",
                        instrument_label="thermometers",
                        instrument_data=instrument_data,
                        instrument_filename=instrument_filename,
                        db_data=db_data,
                        db_filename=db_filename,
                        client=client,
                        sem=sem,
                        session=session,
                        strict_certificate_match=True,
                        default_equipment="Термопреобразователи",
                        label_override="Термопреобразователи",
                        retry_contexts=True,
                        job_id=job_id,
                        template_override=template_override,
                        instrument_kind="thermometers",
                    )
                elif instrument_kind == "level_meters":
                    await _generate_pdf_files(
                        label="level_meters_pdf_files",
                        source_sheet="level_meters",
                        instrument_label="level_meters",
                        instrument_data=instrument_data,
                        instrument_filename=instrument_filename,
                        db_data=db_data,
                        db_filename=db_filename,
                        client=client,
                        sem=sem,
                        session=session,
                        strict_certificate_match=True,
                        default_equipment="Уровнемеры",
                        label_override="Уровнемеры",
                        retry_contexts=True,
                        job_id=job_id,
                        template_override=template_override,
                        instrument_kind="level_meters",
                    )
                elif failed_mode:
                    await _generate_pdf_files(
                        label="manometers_failed_pdf_files",
                        source_sheet="manometers",
                        instrument_label="manometers",
                        instrument_data=instrument_data,
                        instrument_filename=instrument_filename,
                        db_data=db_data,
                        db_filename=db_filename,
                        client=client,
                        sem=sem,
                        session=session,
                        strict_certificate_match=True,
                        default_equipment="Брак манометров",
                        label_override="Брак манометров",
                        retry_contexts=True,
                        mark_failed=True,
                        job_id=job_id,
                        template_override=template_override,
                        instrument_kind="manometers",
                    )
                else:
                    await _generate_pdf_files(
                        label="manometers_pdf_files",
                        source_sheet="manometers",
                        instrument_label="manometers",
                        instrument_data=instrument_data,
                        instrument_filename=instrument_filename,
                        db_data=db_data,
                        db_filename=db_filename,
                        client=client,
                        sem=sem,
                        session=session,
                        strict_certificate_match=True,
                        default_equipment="Манометры",
                        label_override="Манометры",
                        retry_contexts=True,
                        job_id=job_id,
                        template_override=template_override,
                        instrument_kind="manometers",
                    )
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        logger.warning("generation job {} failed: {}", job_id, detail)
        _update_generation_job(job_id, status="error", error=detail, finished=True)
    except Exception as exc:  # pragma: no cover - defensive async task guard
        logger.exception("generation job {} crashed: {}", job_id, exc)
        message = str(exc).strip() or exc.__class__.__name__
        _update_generation_job(job_id, status="error", error=message, finished=True)


@router.post("/jobs", response_model=GenerationJobAcceptedRead, status_code=202)
async def start_generation_job(
    instrument_kind: str = Form(...),
    failed_mode: bool = Form(False),
    channels_count: int = Form(0, ge=0),
    template_id: str | None = Form(None),
    instrument_file: UploadFile = File(...),
    db_file: UploadFile | None = File(default=None),
) -> GenerationJobAcceptedRead:
    resolved_kind = _normalize_instrument_kind(instrument_kind)
    if failed_mode and resolved_kind != "manometers":
        raise HTTPException(
            status_code=400,
            detail="failed mode is supported only for manometers",
        )
    template_override = (template_id or "").strip() or None
    if template_override and template_override not in TEMPLATES:
        raise HTTPException(status_code=400, detail=f"unknown template '{template_override}'")

    instrument_data = await instrument_file.read()
    db_data = await db_file.read() if db_file is not None else None
    if not instrument_data:
        raise HTTPException(status_code=400, detail="empty instrument file")
    if db_file is not None and not db_data:
        raise HTTPException(status_code=400, detail="empty db file")

    await _ensure_pdf_generation_available()
    job = _create_generation_job()
    asyncio.create_task(
        _run_generation_job(
            job_id=job.job_id,
            instrument_kind=resolved_kind,
            failed_mode=failed_mode,
            channels_count=channels_count,
            instrument_data=instrument_data,
            instrument_filename=instrument_file.filename,
            db_data=db_data,
            db_filename=db_file.filename if db_file is not None else None,
            template_override=template_override,
        )
    )
    return job


@router.get("/jobs/{job_id}", response_model=GenerationJobRead)
async def get_generation_job(job_id: str) -> GenerationJobRead:
    return _snapshot_generation_job(job_id)


@router.post("/html-by-excel", response_class=HTMLResponse)
async def html_by_excel(
    instrument_file: UploadFile = File(..., alias="file"),
    db_file: UploadFile | None = File(default=None),
    row: int = 1,
    instrument_kind: str | None = None,
    client: httpx.AsyncClient = Depends(get_http_client),
    sem: asyncio.Semaphore = Depends(get_semaphore),
    session: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Возвращает HTML по тем же данным, что используются в PDF ручках."""

    instrument_data = await instrument_file.read()
    db_data = await db_file.read() if db_file is not None else None

    if not instrument_data:
        raise HTTPException(status_code=400, detail="empty instrument file")
    if db_file is not None and not db_data:
        raise HTTPException(status_code=400, detail="empty db file")

    rows = read_rows_as_dicts(instrument_data)
    if not rows:
        raise HTTPException(status_code=400, detail="no rows in instrument file")

    row_index = max(1, row)
    if row_index > len(rows):
        raise HTTPException(status_code=400, detail="row index is out of range")

    target_row = dict(rows[row_index - 1])

    kind_param = (instrument_kind or "").strip().lower()
    if kind_param and kind_param not in _INSTRUMENT_META:
        raise HTTPException(status_code=400, detail="unknown instrument kind")
    resolved_kind = kind_param or _detect_instrument_kind(target_row)
    meta = _INSTRUMENT_META.get(resolved_kind, _INSTRUMENT_META["manometers"])

    if db_data is not None:
        db_rows = read_rows_with_required_headers(
            db_data,
            header_row=5,
            data_start_row=6,
            required_headers=DB_SERIAL_KEYS,
        )
        if not db_rows:
            raise HTTPException(status_code=400, detail="db file has no serial entries")

        logger.info(
            f"html_by_excel: ingesting {len(db_rows)} registry rows "
            f"from {db_file.filename or 'registry.xlsx'} (kind={resolved_kind})"
        )
        ingest_started = time.perf_counter()
        ingest_result = await ingest_registry_rows(
            session,
            source_file=db_file.filename or "registry.xlsx",
            rows=db_rows,
            source_sheet=meta["source_sheet"],
        )
        logger.info(
            "html_by_excel: registry ingest finished "
            f"processed={ingest_result.get('processed', 0)} "
            f"deactivated={ingest_result.get('deactivated', 0)} "
            f"({time.perf_counter() - ingest_started:.2f}s)"
        )

    registry_repo = RegistryRepository(session)
    lookup_serials = {
        normalize_serial(_extract_first_value(row_data, SERIAL_SOURCE_KEYS)) for row_data in rows
    }
    registry_entries = await registry_repo.find_active_by_serials(lookup_serials)
    db_index = _entries_to_index(registry_entries)

    session_factory = _make_worker_session_factory(session)
    normalized_serial = normalize_serial(_extract_first_value(target_row, SERIAL_SOURCE_KEYS))
    db_entries = db_index.get(normalized_serial or "")

    if db_entries:
        context_item = await _build_context_from_db(
            target_row,
            db_entries=db_entries,
            client=client,
            sem=sem,
            session_factory=session_factory,
            strict_certificate_match=bool(meta["strict_certificate_match"]),
            instrument_kind=resolved_kind,
        )
    else:
        context_item = await _build_context_from_excel_row(
            target_row,
            client=client,
            sem=sem,
            session_factory=session_factory,
            instrument_kind=resolved_kind,
        )
    if context_item.error or not context_item.context:
        raise HTTPException(
            status_code=502,
            detail=context_item.error or "failed to build context",
        )

    ctx = dict(context_item.context)
    if not ctx.get("protocol_number"):
        ctx["protocol_number"] = make_protocol_number(
            ctx.get("verifier_name"),
            ctx.get("verification_date"),
            row_index,
        )

    html = render_protocol_html(ctx)
    out_dir = get_output_dir()
    base_name = suggest_filename(ctx) or suggest_filename(target_row) or "protocol"
    if not base_name.lower().endswith(".html"):
        base_name = f"{base_name}.html"
    out_path = _unique_output_path(out_dir, base_name)
    out_path.write_text(html, encoding="utf-8")

    return HTMLResponse(content=html, media_type="text/html")


@router.post("/controllers/pdf-files")
async def controllers_pdf_files(
    controllers_file: UploadFile = File(...),
    db_file: UploadFile | None = File(default=None),
    client: httpx.AsyncClient = Depends(get_http_client),
    sem: asyncio.Semaphore = Depends(get_semaphore),
    session: AsyncSession = Depends(get_db),
):
    controllers_data = await controllers_file.read()
    db_data = await db_file.read() if db_file is not None else None
    return await _generate_pdf_files(
        label="controllers_pdf_files",
        source_sheet="controllers",
        instrument_label="controllers",
        instrument_data=controllers_data,
        instrument_filename=controllers_file.filename,
        db_data=db_data,
        db_filename=db_file.filename if db_file is not None else None,
        client=client,
        sem=sem,
        session=session,
        strict_certificate_match=False,
        default_equipment="Контроллеры",
        instrument_month_fallback=True,
        instrument_kind="controllers",
    )


@router.post("/manometers/pdf-files")
async def manometers_pdf_files(
    manometers_file: UploadFile = File(...),
    db_file: UploadFile | None = File(default=None),
    client: httpx.AsyncClient = Depends(get_http_client),
    sem: asyncio.Semaphore = Depends(get_semaphore),
    session: AsyncSession = Depends(get_db),
):
    manometers_data = await manometers_file.read()
    db_data = await db_file.read() if db_file is not None else None
    return await _generate_pdf_files(
        label="manometers_pdf_files",
        source_sheet="manometers",
        instrument_label="manometers",
        instrument_data=manometers_data,
        instrument_filename=manometers_file.filename,
        db_data=db_data,
        db_filename=db_file.filename if db_file is not None else None,
        client=client,
        sem=sem,
        session=session,
        strict_certificate_match=True,
        default_equipment="Манометры",
        label_override="Манометры",
        retry_contexts=True,
        instrument_kind="manometers",
    )


@router.post("/manometers/failed/pdf-files")
async def manometers_failed_pdf_files(
    manometers_file: UploadFile = File(...),
    db_file: UploadFile | None = File(default=None),
    client: httpx.AsyncClient = Depends(get_http_client),
    sem: asyncio.Semaphore = Depends(get_semaphore),
    session: AsyncSession = Depends(get_db),
):
    manometers_data = await manometers_file.read()
    db_data = await db_file.read() if db_file is not None else None
    return await _generate_pdf_files(
        label="manometers_failed_pdf_files",
        source_sheet="manometers",
        instrument_label="manometers",
        instrument_data=manometers_data,
        instrument_filename=manometers_file.filename,
        db_data=db_data,
        db_filename=db_file.filename if db_file is not None else None,
        client=client,
        sem=sem,
        session=session,
        strict_certificate_match=True,
        default_equipment="Брак манометров",
        label_override="Брак манометров",
        retry_contexts=True,
        mark_failed=True,
        instrument_kind="manometers",
    )


@router.post("/manometers/html-preview", response_class=HTMLResponse)
async def manometers_html_preview(
    manometers_file: UploadFile = File(...),
    db_file: UploadFile | None = File(default=None),
    row: int = 1,
    client: httpx.AsyncClient = Depends(get_http_client),
    sem: asyncio.Semaphore = Depends(get_semaphore),
    session: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Рендерит HTML по данным manometers_file/db_file для выбранной строки."""

    manometers_data = await manometers_file.read()
    db_data = await db_file.read() if db_file is not None else None

    if not manometers_data:
        raise HTTPException(status_code=400, detail="empty manometers file")
    if db_file is not None and not db_data:
        raise HTTPException(status_code=400, detail="empty db file")

    rows = read_rows_as_dicts(manometers_data)
    if not rows:
        raise HTTPException(status_code=400, detail="no rows in manometers file")

    row_index = max(1, row)
    if row_index > len(rows):
        raise HTTPException(status_code=400, detail="row index is out of range")
    target_row = dict(rows[row_index - 1])

    if db_data is not None:
        db_rows = read_rows_with_required_headers(
            db_data,
            header_row=5,
            data_start_row=6,
            required_headers=DB_SERIAL_KEYS,
        )
        if not db_rows:
            raise HTTPException(status_code=400, detail="db file has no serial entries")

        logger.info(
            f"manometers_html_preview: ingesting {len(db_rows)} registry rows "
            f"from {db_file.filename or 'registry.xlsx'}"
        )
        ingest_started = time.perf_counter()
        ingest_result = await ingest_registry_rows(
            session,
            source_file=db_file.filename or "registry.xlsx",
            rows=db_rows,
            source_sheet="manometers",
        )
        logger.info(
            "manometers_html_preview: registry ingest finished "
            f"processed={ingest_result.get('processed', 0)} "
            f"deactivated={ingest_result.get('deactivated', 0)} "
            f"({time.perf_counter() - ingest_started:.2f}s)"
        )

    registry_repo = RegistryRepository(session)
    lookup_serials = {
        normalize_serial(_extract_first_value(row_data, SERIAL_SOURCE_KEYS)) for row_data in rows
    }
    registry_entries = await registry_repo.find_active_by_serials(lookup_serials)
    db_index = _entries_to_index(registry_entries)

    session_factory = _make_worker_session_factory(session)
    normalized_serial = normalize_serial(_extract_first_value(target_row, SERIAL_SOURCE_KEYS))
    db_entries = db_index.get(normalized_serial or "")

    context_item = await _build_context_from_db(
        target_row,
        db_entries=db_entries,
        client=client,
        sem=sem,
        session_factory=session_factory,
        strict_certificate_match=True,
    )
    if context_item.error or not context_item.context:
        raise HTTPException(
            status_code=502,
            detail=context_item.error or "failed to build context",
        )

    ctx = dict(context_item.context)
    if not ctx.get("protocol_number"):
        ctx["protocol_number"] = make_protocol_number(
            ctx.get("verifier_name"),
            ctx.get("verification_date"),
            row_index,
        )

    html = render_protocol_html(ctx)

    out_dir = get_output_dir()
    base_name = suggest_filename(ctx) or suggest_filename(target_row) or "protocol-preview"
    if not base_name.lower().endswith(".html"):
        base_name = f"{base_name}.html"
    out_path = _unique_output_path(out_dir, base_name)
    out_path.write_text(html, encoding="utf-8")

    return HTMLResponse(content=html, media_type="text/html")


@router.post("/thermometers/pdf-files")
async def thermometers_pdf_files(
    thermometers_file: UploadFile = File(...),
    db_file: UploadFile | None = File(default=None),
    client: httpx.AsyncClient = Depends(get_http_client),
    sem: asyncio.Semaphore = Depends(get_semaphore),
    session: AsyncSession = Depends(get_db),
):
    thermometers_data = await thermometers_file.read()
    db_data = await db_file.read() if db_file is not None else None
    return await _generate_pdf_files(
        label="thermometers_pdf_files",
        source_sheet="thermometers",
        instrument_label="thermometers",
        instrument_data=thermometers_data,
        instrument_filename=thermometers_file.filename,
        db_data=db_data,
        db_filename=db_file.filename if db_file is not None else None,
        client=client,
        sem=sem,
        session=session,
        strict_certificate_match=True,
        default_equipment="Термопреобразователи",
        label_override="Термопреобразователи",
        retry_contexts=True,
        instrument_kind="thermometers",
    )


@router.post("/thermometers/html-preview", response_class=HTMLResponse)
async def thermometers_html_preview(
    thermometers_file: UploadFile = File(...),
    db_file: UploadFile | None = File(default=None),
    row: int = 1,
    client: httpx.AsyncClient = Depends(get_http_client),
    sem: asyncio.Semaphore = Depends(get_semaphore),
    session: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Рендерит HTML по данным thermometers_file/db_file для выбранной строки."""

    thermometers_data = await thermometers_file.read()
    db_data = await db_file.read() if db_file is not None else None

    if not thermometers_data:
        raise HTTPException(status_code=400, detail="empty thermometers file")
    if db_file is not None and not db_data:
        raise HTTPException(status_code=400, detail="empty db file")

    rows = read_rows_as_dicts(thermometers_data)
    if not rows:
        raise HTTPException(status_code=400, detail="no rows in thermometers file")

    row_index = max(1, row)
    if row_index > len(rows):
        raise HTTPException(status_code=400, detail="row index is out of range")
    target_row = dict(rows[row_index - 1])

    if db_data is not None:
        db_rows = read_rows_with_required_headers(
            db_data,
            header_row=5,
            data_start_row=6,
            required_headers=DB_SERIAL_KEYS,
        )
        if not db_rows:
            raise HTTPException(status_code=400, detail="db file has no serial entries")

        logger.info(
            f"thermometers_html_preview: ingesting {len(db_rows)} registry rows "
            f"from {db_file.filename or 'registry.xlsx'}"
        )
        ingest_started = time.perf_counter()
        ingest_result = await ingest_registry_rows(
            session,
            source_file=db_file.filename or "registry.xlsx",
            rows=db_rows,
            source_sheet="thermometers",
        )
        logger.info(
            "thermometers_html_preview: registry ingest finished "
            f"processed={ingest_result.get('processed', 0)} "
            f"deactivated={ingest_result.get('deactivated', 0)} "
            f"({time.perf_counter() - ingest_started:.2f}s)"
        )

    registry_repo = RegistryRepository(session)
    lookup_serials = {
        normalize_serial(_extract_first_value(row_data, SERIAL_SOURCE_KEYS)) for row_data in rows
    }
    registry_entries = await registry_repo.find_active_by_serials(lookup_serials)
    db_index = _entries_to_index(registry_entries)

    session_factory = _make_worker_session_factory(session)
    normalized_serial = normalize_serial(_extract_first_value(target_row, SERIAL_SOURCE_KEYS))
    db_entries = db_index.get(normalized_serial or "")

    context_item = await _build_context_from_db(
        target_row,
        db_entries=db_entries,
        client=client,
        sem=sem,
        session_factory=session_factory,
        strict_certificate_match=True,
    )
    if context_item.error or not context_item.context:
        raise HTTPException(
            status_code=502,
            detail=context_item.error or "failed to build context",
        )

    ctx = dict(context_item.context)
    if not ctx.get("protocol_number"):
        ctx["protocol_number"] = make_protocol_number(
            ctx.get("verifier_name"),
            ctx.get("verification_date"),
            row_index,
        )

    html = render_protocol_html(ctx)

    out_dir = get_output_dir()
    base_name = suggest_filename(ctx) or suggest_filename(target_row) or "protocol-preview"
    if not base_name.lower().endswith(".html"):
        base_name = f"{base_name}.html"
    out_path = _unique_output_path(out_dir, base_name)
    out_path.write_text(html, encoding="utf-8")

    return HTMLResponse(content=html, media_type="text/html")


@router.post("/level-meters/pdf-files")
async def level_meters_pdf_files(
    level_meters_file: UploadFile = File(...),
    db_file: UploadFile | None = File(default=None),
    client: httpx.AsyncClient = Depends(get_http_client),
    sem: asyncio.Semaphore = Depends(get_semaphore),
    session: AsyncSession = Depends(get_db),
):
    level_meters_data = await level_meters_file.read()
    db_data = await db_file.read() if db_file is not None else None
    return await _generate_pdf_files(
        label="level_meters_pdf_files",
        source_sheet="level_meters",
        instrument_label="level_meters",
        instrument_data=level_meters_data,
        instrument_filename=level_meters_file.filename,
        db_data=db_data,
        db_filename=db_file.filename if db_file is not None else None,
        client=client,
        sem=sem,
        session=session,
        strict_certificate_match=True,
        default_equipment="Уровнемеры",
        label_override="Уровнемеры",
        retry_contexts=True,
        instrument_kind="level_meters",
    )


@router.post("/level-meters/html-preview", response_class=HTMLResponse)
async def level_meters_html_preview(
    level_meters_file: UploadFile = File(...),
    db_file: UploadFile | None = File(default=None),
    row: int = 1,
    client: httpx.AsyncClient = Depends(get_http_client),
    sem: asyncio.Semaphore = Depends(get_semaphore),
    session: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Рендерит HTML по данным level_meters_file/db_file для выбранной строки."""

    level_meters_data = await level_meters_file.read()
    db_data = await db_file.read() if db_file is not None else None

    if not level_meters_data:
        raise HTTPException(status_code=400, detail="empty level_meters file")
    if db_file is not None and not db_data:
        raise HTTPException(status_code=400, detail="empty db file")

    rows = read_rows_as_dicts(level_meters_data)
    if not rows:
        raise HTTPException(status_code=400, detail="no rows in level_meters file")

    row_index = max(1, row)
    if row_index > len(rows):
        raise HTTPException(status_code=400, detail="row index is out of range")
    target_row = dict(rows[row_index - 1])

    if db_data is not None:
        db_rows = read_rows_with_required_headers(
            db_data,
            header_row=5,
            data_start_row=6,
            required_headers=DB_SERIAL_KEYS,
        )
        if not db_rows:
            raise HTTPException(status_code=400, detail="db file has no serial entries")

        logger.info(
            f"level_meters_html_preview: ingesting {len(db_rows)} registry rows "
            f"from {db_file.filename or 'registry.xlsx'}"
        )
        ingest_started = time.perf_counter()
        ingest_result = await ingest_registry_rows(
            session,
            source_file=db_file.filename or "registry.xlsx",
            rows=db_rows,
            source_sheet="level_meters",
        )
        logger.info(
            "level_meters_html_preview: registry ingest finished "
            f"processed={ingest_result.get('processed', 0)} "
            f"deactivated={ingest_result.get('deactivated', 0)} "
            f"({time.perf_counter() - ingest_started:.2f}s)"
        )

    registry_repo = RegistryRepository(session)
    lookup_serials = {
        normalize_serial(_extract_first_value(row_data, SERIAL_SOURCE_KEYS)) for row_data in rows
    }
    registry_entries = await registry_repo.find_active_by_serials(lookup_serials)
    db_index = _entries_to_index(registry_entries)

    session_factory = _make_worker_session_factory(session)
    normalized_serial = normalize_serial(_extract_first_value(target_row, SERIAL_SOURCE_KEYS))
    db_entries = db_index.get(normalized_serial or "")

    context_item = await _build_context_from_db(
        target_row,
        db_entries=db_entries,
        client=client,
        sem=sem,
        session_factory=session_factory,
        strict_certificate_match=True,
    )
    if context_item.error or not context_item.context:
        raise HTTPException(
            status_code=502,
            detail=context_item.error or "failed to build context",
        )

    ctx = dict(context_item.context)
    if not ctx.get("protocol_number"):
        ctx["protocol_number"] = make_protocol_number(
            ctx.get("verifier_name"),
            ctx.get("verification_date"),
            row_index,
        )

    html = render_protocol_html(ctx)

    out_dir = get_output_dir()
    base_name = suggest_filename(ctx) or suggest_filename(target_row) or "protocol-preview"
    if not base_name.lower().endswith(".html"):
        base_name = f"{base_name}.html"
    out_path = _unique_output_path(out_dir, base_name)
    out_path.write_text(html, encoding="utf-8")

    return HTMLResponse(content=html, media_type="text/html")
