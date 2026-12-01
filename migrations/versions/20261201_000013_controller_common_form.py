"""Общая контроллерная форма для типов без отдельного шаблона

Revision ID: 20261201_000013_controller_common_form
Revises: 20261015_000012_drop_protocol_forms
Create Date: 2026-12-01 18:00:00.000000

До этой миграции любой контроллер, для которого не было правила, падал в эвристику
``resolve_template_id`` и получал манометровую форму ``pressure_common``. Теперь у контроллеров
есть общая форма ``controller_common``; правила ниже делают это соответствие явным и editable,
а ``resolve_form`` дополнительно страхует неизвестные типы по виду прибора.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "20261201_000013_controller_common_form"
down_revision = "20261015_000012_drop_protocol_forms"
branch_labels = None
depends_on = None


# (instrument_kind, match_field, match_value, template_id, priority)
_SEED_RULES: list[tuple[str, str, str, str, int]] = [
    # Типы, которые встречались в выгрузках контроллеров и не имели отдельной формы.
    ("controllers", "mitype_number", "22734-11", "controller_common", 26),
    ("controllers", "mitype_number", "23414-10", "controller_common", 26),
    ("controllers", "mitype_number", "53503-13", "controller_common", 26),
    ("controllers", "mitype_number", "57793-14", "controller_common", 26),
    ("controllers", "mitype_number", "63078-16", "controller_common", 26),
    ("controllers", "mitype_number", "63966-16", "controller_common", 26),
    ("controllers", "mitype_number", "64153-16", "controller_common", 26),
    ("controllers", "mitype_number", "64237-16", "controller_common", 26),
    ("controllers", "mitype_number", "65683-16", "controller_common", 26),
    ("controllers", "mitype_number", "66213-16", "controller_common", 26),
    ("controllers", "mitype_number", "66697-17", "controller_common", 26),
    ("controllers", "mitype_number", "72684-18", "controller_common", 26),
    ("controllers", "mitype_number", "74165-19", "controller_common", 26),
    # Ключевые слова — на случай новой модификации с тем же семейством.
    ("controllers", "title_keyword", "КОНТРОЛЛЕР", "controller_common", 26),
    ("controllers", "title_keyword", "УВП", "controller_common", 26),
    ("controllers", "title_keyword", "МСКУ", "controller_common", 26),
    ("controllers", "title_keyword", "БСД", "controller_common", 26),
    ("controllers", "title_keyword", "SIMATIC", "controller_common", 26),
    ("controllers", "title_keyword", "ET200", "controller_common", 26),
    ("controllers", "title_keyword", "ЕТ200", "controller_common", 26),
    ("controllers", "title_keyword", "МК-574", "controller_common", 26),
    ("controllers", "title_keyword", "МК-576", "controller_common", 26),
    ("controllers", "title_keyword", "ПК 5000", "controller_common", 26),
    ("controllers", "title_keyword", "ПК 6000", "controller_common", 26),
    ("controllers", "title_keyword", "ВЫЧИСЛИТЕЛ", "controller_common", 26),
]


def upgrade() -> None:
    rules_table = sa.table(
        "template_binding_rules",
        sa.column("instrument_kind", sa.String),
        sa.column("match_field", sa.String),
        sa.column("match_value", sa.String),
        sa.column("template_id", sa.String),
        sa.column("priority", sa.Integer),
        sa.column("is_active", sa.Boolean),
    )
    op.bulk_insert(
        rules_table,
        [
            {
                "instrument_kind": kind,
                "match_field": match_field,
                "match_value": match_value,
                "template_id": template_id,
                "priority": priority,
                "is_active": True,
            }
            for kind, match_field, match_value, template_id, priority in _SEED_RULES
        ],
    )


def downgrade() -> None:
    op.execute(
        sa.text("DELETE FROM template_binding_rules WHERE template_id = 'controller_common'")
    )
