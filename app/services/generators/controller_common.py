from __future__ import annotations

from random import uniform

from .base import GenInput, TableGenerator

SET_VALUES_MA: tuple[float, ...] = (4.0, 8.0, 12.0, 16.0, 20.0)
SPAN_MA: float = max(SET_VALUES_MA) - min(SET_VALUES_MA)


def _fmt(value: float, digits: int) -> str:
    return f"{value:.{digits}f}"


def _fmt_pct(value: float) -> str:
    return f"{value:.3f}".rstrip("0").rstrip(".")


class ControllerCommon(TableGenerator):
    """Таблица результатов для контроллеров без отдельной формы.

    Форма повторяет контроллерную (каналы и точки 4/8/12/16/20 мА), но, в отличие от
    ``controller_65685_16``, предел допускаемой погрешности берётся из данных строки, а не
    зашит как «±0,1 %». Так один и тот же шаблон годится для МСКУ, УВП, ПЛК и т.п.
    """

    def generate(self, gi: GenInput) -> dict[str, object]:
        channels = max(1, int(gi.ctx.get("channels_count") or 4))
        allowable_pct = float(
            gi.allowable_error.value(ref=gi.range_max, fsv=gi.range_max, ctx=gi.ctx)
        )
        # Держим синтетические отклонения внутри допуска, но не шире 0,5 мА: для класса 1,5
        # это даёт правдоподобные ±0,2 мА, для 0,1 % — прежние ±0,015 мА.
        delta_limit = min(max(SPAN_MA * abs(allowable_pct) / 100.0 * 0.9, 0.001), 0.5)

        rows: list[dict[str, str]] = []
        for channel in range(1, channels + 1):
            for idx, set_ma in enumerate(SET_VALUES_MA):
                delta = uniform(-delta_limit, delta_limit)
                measured = set_ma + delta
                error_pct = (delta / SPAN_MA) * 100.0

                rows.append(
                    {
                        "channel": str(channel) if idx == 0 else "",
                        "set_value": _fmt(set_ma, 3),
                        "measured_value": _fmt(measured, 3),
                        "error_pct": _fmt(error_pct, 3),
                    }
                )

        return {
            "rows": rows,
            "unit_label": "мА",
            "allowable_error": f"{allowable_pct:.2f}",
            "allowable_note": (
                f"- ± {_fmt_pct(allowable_pct)} % — пределы допускаемой приведенной "
                "погрешности в рабочих условиях"
            ),
        }


GENERATOR = ControllerCommon()
TEMPLATE_ID = "controller_common"
