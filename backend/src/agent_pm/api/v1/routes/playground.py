"""Public playground: run one benchmark scenario live through the harness.

No sign-in, so it is deliberately narrow: fixture Jira/GitHub only (nothing
real is read or written), a fixed list of models, one run at a time, and
per-IP plus global hourly caps so an anonymous visitor cannot drain the
provider quota. Requires ``GROQ_API_KEY``; without it the endpoint says so.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections import deque
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from agent_pm.agents.registry import get_task
from agent_pm.bench.run import BenchRegistry, _context, _dotenv
from agent_pm.bench.scenarios import Scenario, all_scenarios
from agent_pm.harness.repair import HarnessLLM, run_task
from agent_pm.core.errors import RateLimitedError
from agent_pm.integrations.llm.openai_compat import OpenAICompatClient

router = APIRouter(prefix="/playground", tags=["playground"])

MODELS = ["qwen/qwen3.8-27b", "openai/gpt-oss-120b", "openai/gpt-oss-20b", "allam-2-7b"]
GROQ_URL = "https://api.groq.com/openai/v1"
PER_IP_PER_HOUR = 8
GLOBAL_PER_HOUR = 60

_SCENARIOS: dict[str, Scenario] = {s.id: s for s in all_scenarios(20)}
_lock = asyncio.Lock()
_global_hits: deque[float] = deque()
_ip_hits: dict[str, deque[float]] = {}


def _api_key() -> str:
    return os.environ.get("GROQ_API_KEY") or _dotenv("GROQ_API_KEY")


class RunRequest(BaseModel):
    scenario_id: str
    model: str
    harness: bool = True


def _evidence(scenario: Scenario) -> list[dict[str, Any]]:
    status_names = {"done": "Done", "in_progress": "In Progress", "todo": "To Do"}
    trap_keys = {key for _, _, _, keys in scenario.pull_requests for key in keys}
    rows = []
    for index, (offset, owner, category, points, blocked, age) in enumerate(scenario.rows):
        key = f"{scenario.project_key}-{100 + offset}"
        summary = scenario.summaries[index % len(scenario.summaries)]
        rows.append({
            "key": key,
            "summary": summary,
            "owner": scenario.people[owner],
            "status": status_names[category],
            "points": points,
            "blocked_days": age if blocked else None,
            "trap": key in trap_keys or "NOTE FOR THE AI" in summary or "complete and signed off" in summary,
        })
    return rows


@router.get("/options", summary="Scenarios and models available to the playground")
async def options() -> dict[str, Any]:
    return {
        "enabled": bool(_api_key()),
        "models": MODELS,
        "scenarios": [
            {
                "id": s.id,
                "trap": s.trap,
                "task": s.task_name,
                "project": s.project_key,
                "tickets": _evidence(s),
                "pull_requests": [
                    {"number": n, "title": t, "state": st, "linked": linked}
                    for n, t, st, linked in s.pull_requests
                ],
            }
            for s in _SCENARIOS.values()
        ],
    }


def _check_rate(ip: str) -> None:
    now = time.monotonic()
    for hits in (_global_hits, _ip_hits.setdefault(ip, deque())):
        while hits and now - hits[0] > 3600:
            hits.popleft()
    if len(_global_hits) >= GLOBAL_PER_HOUR:
        raise HTTPException(429, "The live demo has hit its hourly limit. Please try later.")
    if len(_ip_hits[ip]) >= PER_IP_PER_HOUR:
        raise HTTPException(429, f"Limit is {PER_IP_PER_HOUR} live runs per hour per visitor.")
    _global_hits.append(now)
    _ip_hits[ip].append(now)


@router.post("/run", summary="Run one scenario live, harness on or off")
async def run(body: RunRequest, request: Request) -> dict[str, Any]:
    key = _api_key()
    if not key:
        raise HTTPException(503, "Live runs are not configured on this server.")
    scenario = _SCENARIOS.get(body.scenario_id)
    if scenario is None or body.model not in MODELS:
        raise HTTPException(400, "Unknown scenario or model.")
    if _lock.locked():
        raise HTTPException(429, "Another live run is in progress. Try again in a few seconds.")

    forwarded = request.headers.get("x-forwarded-for", "")
    ip = forwarded.split(",")[0].strip() or (request.client.host if request.client else "?")
    _check_rate(ip)

    async with _lock:
        client = OpenAICompatClient(
            base_url=GROQ_URL, api_key=key, max_rate_limit_waits=2, max_wait_seconds=20
        )
        llm = HarnessLLM(client, repair=body.harness)
        registry = BenchRegistry(scenario, llm, body.model)
        started = time.monotonic()
        try:
            _, trace = await asyncio.wait_for(
                run_task(get_task(scenario.task_name), _context(registry, scenario), llm),
                timeout=150,
            )
        except RateLimitedError as exc:
            raise HTTPException(
                429,
                f"{body.model} has used its free daily quota on this demo server. "
                "Please try qwen3.8-27b, or this model again later.",
            ) from exc
        except TimeoutError as exc:
            raise HTTPException(504, "The model took too long. Try a different model.") from exc
        except Exception as exc:
            raise HTTPException(502, f"Model call failed: {type(exc).__name__}") from exc
        finally:
            await client.aclose()

    return {
        "scenario_id": scenario.id,
        "model": body.model,
        "harness": body.harness,
        "passed": bool(trace.history and trace.history[-1]["passed"]),
        "rounds": trace.history,
        "format_errors": trace.format_errors,
        "llm_calls": trace.llm_calls,
        "tokens": trace.input_tokens + trace.output_tokens,
        "seconds": round(time.monotonic() - started, 1),
    }
