from app.services.generators.base import FixedPctTol, GenInput
from app.services.generators.controller_common import GENERATOR, SET_VALUES_MA, TEMPLATE_ID
from app.services.templates import resolve_template_id


def _gen_input(channels: int = 4, allowable: float = 1.5) -> GenInput:
    return GenInput(
        range_min=0.0,
        range_max=20.0,
        unit="мА",
        points=len(SET_VALUES_MA),
        allowable_error=FixedPctTol(allowable),
        allowable_variation=FixedPctTol(allowable),
        ctx={"template_id": TEMPLATE_ID, "channels_count": channels},
    )


def test_controller_common_uses_the_row_allowable(monkeypatch):
    monkeypatch.setattr(
        "app.services.generators.controller_common.uniform",
        lambda *_args, **_kwargs: 0.0,
    )

    result = GENERATOR.generate(_gen_input(channels=3, allowable=1.5))

    assert result["unit_label"] == "мА"
    assert result["allowable_error"] == "1.50"
    assert result["allowable_note"] == (
        "- ± 1.5 % — пределы допускаемой приведенной погрешности в рабочих условиях"
    )
    assert len(result["rows"]) == 3 * len(SET_VALUES_MA)
    assert [row["channel"] for row in result["rows"] if row["channel"]] == ["1", "2", "3"]


def test_controller_common_keeps_errors_inside_the_allowable():
    result = GENERATOR.generate(_gen_input(channels=2, allowable=0.1))

    for row in result["rows"]:
        assert abs(float(row["error_pct"])) <= 0.1


def test_controller_common_defaults_to_four_channels(monkeypatch):
    monkeypatch.setattr(
        "app.services.generators.controller_common.uniform",
        lambda *_args, **_kwargs: 0.0,
    )

    assert len(GENERATOR.generate(_gen_input(channels=0))["rows"]) == 4 * len(SET_VALUES_MA)


def test_controller_common_is_registered():
    from app.services.generators.registry import get_by_template

    assert TEMPLATE_ID == "controller_common"
    assert get_by_template(TEMPLATE_ID) is GENERATOR


def test_unknown_controller_falls_back_to_the_controller_form():
    assert (
        resolve_template_id(
            "МП 208-011-2022",
            "53503-13",
            "Вычислители",
            instrument_kind="controllers",
        )
        == "controller_common"
    )
    # Без вида прибора поведение прежнее — манометровый дефолт.
    assert resolve_template_id("МП 208-011-2022", "53503-13", "Вычислители") == "pressure_common"


def test_known_controller_types_keep_their_own_forms():
    assert (
        resolve_template_id("", "43790-12", "Контроллеры", instrument_kind="controllers")
        == "controller_43790_12"
    )
    assert (
        resolve_template_id("МИ 2539-99", "66697-17", "SIMATIC", instrument_kind="controllers")
        == "controller_65685_16"
    )
