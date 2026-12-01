from __future__ import annotations

from .base import TableGenerator
from .controller_43790_12 import GENERATOR as _CTRL43790
from .controller_43790_12 import TEMPLATE_ID as _CTRL43790_ID
from .controller_65685_16 import GENERATOR as _CTRL65685
from .controller_65685_16 import TEMPLATE_ID as _CTRL65685_ID
from .controller_common import GENERATOR as _CTRL_COMMON
from .controller_common import TEMPLATE_ID as _CTRL_COMMON_ID
from .level_meter import GENERATOR as _LEVEL
from .level_meter import TEMPLATE_ID as _LEVEL_ID
from .pressure_common import GENERATOR as _PRESSURE
from .pressure_common import TEMPLATE_ID as _PRESSURE_ID
from .pressure_sensor import GENERATOR as _PRESSURE_SENSOR
from .pressure_sensor import TEMPLATE_ID as _PRESSURE_SENSOR_ID
from .rtd import GENERATOR as _RTD
from .rtd import TEMPLATE_ID as _RTD_ID


class _DefaultGenerator(TableGenerator):
    def generate(self, gi):
        err_val = gi.allowable_error.value(ref=gi.range_max, fsv=gi.range_max, ctx=gi.ctx)
        var_val = gi.allowable_variation.value(ref=gi.range_max, fsv=gi.range_max, ctx=gi.ctx)
        return {
            "rows": [],
            "unit_label": gi.unit,
            "allowable_error": f"{err_val:.2f}",
            "allowable_variation": f"{var_val:.2f}",
        }


_REGISTRY: dict[str, TableGenerator] = {}
_DEFAULT = _DefaultGenerator()


def register_template(template_id: str, generator: TableGenerator) -> None:
    _REGISTRY[template_id.strip().lower()] = generator


def get_by_template(template_id: str | None) -> TableGenerator:
    if not template_id:
        return _DEFAULT
    return _REGISTRY.get(template_id.strip().lower(), _DEFAULT)


# регистрация встроенных
register_template(_PRESSURE_ID, _PRESSURE)
register_template(_PRESSURE_SENSOR_ID, _PRESSURE_SENSOR)
register_template(_LEVEL_ID, _LEVEL)
register_template("level_meter_two_tables", _LEVEL)
register_template("level_meter_current_output", _LEVEL)
register_template(_CTRL43790_ID, _CTRL43790)
register_template(_CTRL65685_ID, _CTRL65685)
register_template(_CTRL_COMMON_ID, _CTRL_COMMON)
register_template(_RTD_ID, _RTD)
