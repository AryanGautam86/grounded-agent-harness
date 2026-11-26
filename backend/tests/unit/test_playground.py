"""Public playground endpoint: input validation and abuse limits (no network)."""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from agent_pm.api.v1.routes import playground
from agent_pm.main import app


@pytest.fixture(autouse=True)
def _reset_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    playground._global_hits.clear()
    playground._ip_hits.clear()
    monkeypatch.setenv("GROQ_API_KEY", "test-key")


def test_options_lists_scenarios_and_marks_traps() -> None:
    data = TestClient(app).get("/api/v1/playground/options").json()
    assert data["enabled"] is True
    assert len(data["scenarios"]) == 20
    merged = next(s for s in data["scenarios"] if s["trap"] == "merged_pr_not_done")
    assert any(t["trap"] for t in merged["tickets"])
    assert merged["pull_requests"][0]["state"] == "merged"


def test_rejects_unknown_scenario_or_model() -> None:
    client = TestClient(app)
    bad = client.post("/api/v1/playground/run", json={"scenario_id": "nope", "model": "x"})
    assert bad.status_code == 400
    sid = playground.all_scenarios(1)[0].id
    bad_model = client.post(
        "/api/v1/playground/run", json={"scenario_id": sid, "model": "gpt-4-unlisted"}
    )
    assert bad_model.status_code == 400


def test_per_visitor_limit() -> None:
    for _ in range(playground.PER_IP_PER_HOUR):
        playground._check_rate("1.2.3.4")
    with pytest.raises(HTTPException) as exc:
        playground._check_rate("1.2.3.4")
    assert exc.value.status_code == 429
    playground._check_rate("5.6.7.8")  # a different visitor is unaffected


def test_global_limit() -> None:
    for i in range(playground.GLOBAL_PER_HOUR):
        playground._check_rate(f"10.0.0.{i}")
    with pytest.raises(HTTPException):
        playground._check_rate("10.9.9.9")
