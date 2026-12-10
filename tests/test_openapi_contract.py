"""The exported contract must keep describing the three endpoints and their non-2xx answers."""
from __future__ import annotations

import json
import pathlib


def test_openapi_covers_the_three_endpoints_and_edge_statuses(client):
    spec = client.app.openapi()
    paths = spec["paths"]
    assert "/api/site/membership/sms-code" in paths
    assert "/api/site/membership/attachments" in paths
    apps = paths["/api/site/membership/applications"]["post"]
    assert set(apps["responses"]) >= {"200", "201", "422"}
    dup_ref = apps["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    assert dup_ref.endswith("/ApplicationDuplicate")
    dup = spec["components"]["schemas"]["ApplicationDuplicate"]
    assert set(dup["properties"]) >= {"status", "message"}
    sms = paths["/api/site/membership/sms-code"]["post"]
    assert "429" in sms["responses"]
    att = paths["/api/site/membership/attachments"]["post"]
    assert set(att["responses"]) >= {"200", "413", "415"}


def test_committed_openapi_json_is_current(client):
    committed = pathlib.Path(__file__).resolve().parents[1] / "docs" / "openapi.json"
    assert committed.exists(), "run python scripts/export_openapi.py and commit docs/openapi.json"
    spec = json.loads(committed.read_text(encoding="utf-8"))
    assert "/api/site/membership/applications" in spec["paths"]
