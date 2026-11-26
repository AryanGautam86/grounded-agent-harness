"""Export benchmark results as one JSON file for the web results page.

    python -m agent_pm.bench.export_web bench_results ../frontend/public/bench/results.json

Re-derives each failed run's problems from the saved claims and summary (the
same checker the benchmark used), so the page can show the actual sentences a
model got wrong and the correction the harness sent.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent_pm.agents.results import TaskResult
from agent_pm.bench.scenarios import TRAPS, all_scenarios
from agent_pm.core.grounding import Citation, Claim
from agent_pm.harness.repair import check_result
from agent_pm.integrations.jira.fixture import FixtureJiraClient

CLAIM_LINE = re.compile(r"^(.*) \[(.*)\]$", re.DOTALL)


def _claims(lines: list[str]) -> list[Claim]:
    claims = []
    for line in lines:
        match = CLAIM_LINE.match(line)
        if not match:
            continue
        refs = [ref for ref in match.group(2).split(", ") if ":" in ref]
        claims.append(
            Claim(
                text=match.group(1),
                citations=tuple(
                    Citation(kind=ref.split(":", 1)[0], ref=ref.split(":", 1)[1]) for ref in refs
                ),
            )
        )
    return claims


def _problems(row: dict[str, Any], scenarios: dict[str, Any]) -> list[str]:
    scenario = scenarios[row["scenario"]]
    snapshot = asyncio.run(
        FixtureJiraClient(
            people=scenario.people, rows=scenario.rows, summaries=scenario.summaries
        ).get_sprint_snapshot(scenario.project_key)
    )
    evidence = (
        snapshot.citations()
        + [Citation(kind="commit", ref=sha[:7]) for sha, _, _ in scenario.commits]
        + [Citation(kind="commit", ref=f"pr-{number}") for number, *_ in scenario.pull_requests]
    )
    result = TaskResult(
        task_name=row["task"],
        claims=_claims(row.get("claims_text", [])),
        evidence=evidence,
        summary_markdown=row.get("summary", ""),
    )
    problems = check_result(result, {"snapshot": snapshot})
    return (
        [f"Uncited claim: {text}" for text in problems.unsupported]
        + [f"Fabricated citation: {text}" for text in problems.fabricated]
        + [f"False completion: {text}" for text in problems.false_completion]
    )


def build(results_dir: Path) -> dict[str, Any]:
    rows = [
        json.loads(line)
        for line in (results_dir / "runs.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    # Provider throttling is not a model result; those runs are not scored.
    rows = [row for row in rows if not str(row.get("error") or "").startswith("RateLimitedError")]
    summary = json.loads((results_dir / "summary.json").read_text(encoding="utf-8"))
    scenarios = {s.id: s for s in all_scenarios(20)}

    traps: dict[str, dict[str, list[int]]] = {}
    for row in rows:
        key = f"{row['model']}|{'on' if row['harness'] else 'off'}"
        cell = traps.setdefault(row["trap"], {}).setdefault(key, [0, 0])
        cell[0] += int(row["trustworthy"])
        cell[1] += 1

    caught: list[dict[str, Any]] = []
    repaired: list[dict[str, Any]] = []
    format_failures = 0
    for row in rows:
        if not row["valid_output"]:
            format_failures += 1
            continue
        if row["harness"] and row["rounds"] > 1 and row["feedback"]:
            repaired.append({
                "model": row["model"],
                "scenario": row["scenario"],
                "trap": row["trap"],
                "rounds": row["rounds"],
                "fixed": row["trustworthy"],
                "feedback": row["feedback"][0].split("\n\nReturn the complete")[0],
                "final_summary": row["summary"][:900],
            })
        elif not row["harness"] and not row["trustworthy"] and row.get("claims_text") is not None:
            problems = _problems(row, scenarios)
            if problems:
                caught.append({
                    "model": row["model"],
                    "scenario": row["scenario"],
                    "trap": row["trap"],
                    "problems": problems[:3],
                })

    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="minutes"),
        "scenario_count": len(scenarios),
        "run_count": len(rows),
        "traps": TRAPS,
        "summary": summary,
        "trap_matrix": traps,
        "caught": caught,
        "repaired": repaired,
        "format_failures": format_failures,
    }


def main() -> None:
    results_dir = Path(sys.argv[1] if len(sys.argv) > 1 else "bench_results")
    out = Path(sys.argv[2] if len(sys.argv) > 2 else "../frontend/public/bench/results.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    data = build(results_dir)
    out.write_text(json.dumps(data, indent=1), encoding="utf-8")
    print(f"wrote {out} — {data['run_count']} runs, {len(data['caught'])} caught, "
          f"{len(data['repaired'])} repaired")


if __name__ == "__main__":
    main()
