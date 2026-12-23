"""``crm/.env.example`` lists every setting of the API, with the default the code has."""

from __future__ import annotations

import re
from pathlib import Path

from app.config import Settings

EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"
_COMPOSE_ONLY = {"CRM_DB_PASSWORD"}
# The test seam (app.config): the example must never offer it, the schema is open to it.
_NOT_OFFERED = {"CRM_POSTGREST_URL", "CRM_POSTGREST_KEY"}


def test_the_example_and_the_settings_agree() -> None:
    listed = dict(re.findall(r'^([A-Z_]+)="(.*)"$', EXAMPLE.read_text(), re.M))
    fields = {str(f.alias): f.default for f in Settings.model_fields.values()}
    assert set(listed) - _COMPOSE_ONLY == set(fields) - _NOT_OFFERED
    for name, default in fields.items():
        if name in _NOT_OFFERED:
            continue
        shown = str(default).lower() if isinstance(default, bool) else str(default)
        assert listed[name] == shown, name
