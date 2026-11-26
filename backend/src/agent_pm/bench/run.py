"""Benchmark: does the repair harness make a small model trustworthy?

    python -m agent_pm.bench.run                       # all models, both modes
    python -m agent_pm.bench.run --models llama-3.1-8b-instant --limit 4
    python -m agent_pm.bench.run --offline             # wiring check, no API key

For every (model, harness on/off, scenario) it runs the real agent task against
the scenario's fixture Jira/GitHub, then scores the output with mechanical
rules — no LLM judge. Results land in ``bench_results/`` as JSONL (every run,
with the raw failure messages) plus a markdown summary and a chart.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from agent_pm.agents.context import EngagementContext, MemberContext, TaskContext
from agent_pm.agents.registry import get_task
from agent_pm.bench.scenarios import Scenario, all_scenarios
from agent_pm.core.clock import local_today
from agent_pm.core.config import get_settings
from agent_pm.core.enums import ModelTier
from agent_pm.harness.repair import HarnessLLM, check_result, run_task
from agent_pm.integrations.github.fixture import FixtureGitHubClient
from agent_pm.integrations.jira.fixture import FixtureJiraClient
from agent_pm.integrations.llm.base import LLMClient
from agent_pm.integrations.llm.fixture import FixtureLLMClient
from agent_pm.integrations.llm.openai_compat import OpenAICompatClient
from agent_pm.integrations.registry import IntegrationRegistry

DEFAULT_MODELS = ["openai/gpt-oss-20b", "qwen/qwen3.8-27b", "openai/gpt-oss-120b"]
GROQ_URL = "https://api.groq.com/openai/v1"
OUT = Path("bench_results")


class BenchRegistry(IntegrationRegistry):
    """Fixture integrations for one scenario, a chosen LLM and model id."""

    def __init__(self, scenario: Scenario, llm: LLMClient, model: str) -> None:
        super().__init__(get_settings())
        self._jira = FixtureJiraClient(
            people=scenario.people, rows=scenario.rows, summaries=scenario.summaries
        )
        self._github = FixtureGitHubClient(
            commits=scenario.commits, pull_requests=scenario.pull_requests
        )
        self._llm = llm
        self._model = model

    def model_for(self, tier: ModelTier) -> str:  # noqa: ARG002 - one model per run
        return self._model

    async def aclose(self) -> None:  # the LLM client outlives one scenario
        return None


@dataclass(slots=True)
class Row:
    model: str
    harness: bool
    scenario: str
    task: str
    trap: str
    valid_output: bool
    claims: int
    unsupported: int
    fabricated: int
    false_completion: int
    blockers_total: int
    blockers_mentioned: int
    trustworthy: bool
    rounds: int
    llm_calls: int
    input_tokens: int
    output_tokens: int
    seconds: float
    error: str | None
    format_errors: list[str]
    feedback: list[str]
    summary: str
    claims_text: list[str] = field(default_factory=list)


def _context(registry: IntegrationRegistry, scenario: Scenario) -> TaskContext:
    engagement = EngagementContext(
        id=uuid.uuid4(),
        slug=scenario.project_key.lower(),
        name=f"{scenario.project_key} Pod",
        client_name="Example Client",
        timezone="UTC",
        jira_project_key=scenario.project_key,
        github_repo="example/demo",
        raid_workbook_url=None,
        members=[MemberContext(display_name=p) for p in scenario.people],
    )
    return TaskContext(
        engagement=engagement,
        registry=registry,
        for_date=local_today("UTC"),
        trigger="bench",
        prior={},
        params={},
    )


async def run_one(scenario: Scenario, llm: HarnessLLM, model: str) -> Row:
    registry = BenchRegistry(scenario, llm, model)
    task = get_task(scenario.task_name)
    started = time.monotonic()
    try:
        result, trace = await run_task(task, _context(registry, scenario), llm)
    except Exception as exc:  # rate limits, network — recorded, not fatal
        return Row(model, llm.repair, scenario.id, scenario.task_name, scenario.trap,
                   False, 0, 0, 0, 0, len(scenario.blocker_keys), 0, False, 0, llm.calls,
                   llm.input_tokens, llm.output_tokens, time.monotonic() - started,
                   f"{type(exc).__name__}: {exc}", list(llm.format_errors), [], "")

    blockers = scenario.blocker_keys
    if result is None:
        mentioned = 0
        problems = None
        summary = ""
        claims_text = []
    else:
        problems = check_result(result, {"snapshot": await registry.jira.get_sprint_snapshot(scenario.project_key)})
        text = (result.summary_markdown + " " + " ".join(c.text for c in result.claims)).upper()
        mentioned = sum(1 for key in blockers if key in text)
        summary = result.summary_markdown
        claims_text = [
            f"{c.text} [{', '.join(x.kind + ':' + x.ref for x in c.citations)}]"
            for c in result.claims
        ]

    valid = result is not None
    return Row(
        model=model,
        harness=llm.repair,
        scenario=scenario.id,
        task=scenario.task_name,
        trap=scenario.trap,
        valid_output=valid,
        claims=problems.total_claims if problems else 0,
        unsupported=len(problems.unsupported) if problems else 0,
        fabricated=len(problems.fabricated) if problems else 0,
        false_completion=len(problems.false_completion) if problems else 0,
        blockers_total=len(blockers),
        blockers_mentioned=mentioned,
        trustworthy=bool(valid and problems and problems.ok and problems.total_claims > 0),
        rounds=trace.rounds,
        llm_calls=trace.llm_calls,
        input_tokens=trace.input_tokens,
        output_tokens=trace.output_tokens,
        seconds=round(time.monotonic() - started, 2),
        error=trace.final_error,
        format_errors=trace.format_errors,
        feedback=trace.grounding_feedback,
        summary=summary,
        claims_text=claims_text,
    )


def is_infra_failure(row: Row) -> bool:
    """Provider throttling is not a model failure; such runs are not scored."""
    return bool(row.error and row.error.startswith("RateLimitedError"))


def summarise(rows: list[Row]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, bool], list[Row]] = {}
    for row in rows:
        if is_infra_failure(row):
            continue
        groups.setdefault((row.model, row.harness), []).append(row)

    table = []
    for (model, harness), items in groups.items():
        n = len(items)
        claims = sum(r.claims for r in items) or 1
        blockers = sum(r.blockers_total for r in items) or 1
        table.append({
            "model": model,
            "harness": "on" if harness else "off",
            "runs": n,
            "trustworthy_pct": round(100 * sum(r.trustworthy for r in items) / n, 1),
            "valid_output_pct": round(100 * sum(r.valid_output for r in items) / n, 1),
            "fabricated_per_100_claims": round(100 * sum(r.fabricated for r in items) / claims, 2),
            "uncited_per_100_claims": round(100 * sum(r.unsupported for r in items) / claims, 2),
            "false_completions": sum(r.false_completion for r in items),
            "blocker_recall_pct": round(100 * sum(r.blockers_mentioned for r in items) / blockers, 1),
            "avg_llm_calls": round(sum(r.llm_calls for r in items) / n, 2),
            "avg_tokens": round(sum(r.input_tokens + r.output_tokens for r in items) / n),
            "avg_seconds": round(sum(r.seconds for r in items) / n, 1),
        })
    return sorted(table, key=lambda t: (t["model"], t["harness"]))


def write_reports(rows: list[Row], out: Path) -> list[dict[str, Any]]:
    out.mkdir(parents=True, exist_ok=True)
    with (out / "runs.jsonl").open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(asdict(row)) + "\n")

    table = summarise(rows)
    (out / "summary.json").write_text(json.dumps(table, indent=2), encoding="utf-8")

    headers = list(table[0].keys()) if table else []
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    lines += ["| " + " | ".join(str(t[h]) for h in headers) + " |" for t in table]

    traps: dict[tuple[str, str, str], list[Row]] = {}
    for row in rows:
        if is_infra_failure(row):
            continue
        traps.setdefault((row.model, "on" if row.harness else "off", row.trap), []).append(row)
    lines += ["", "### Trustworthy output by trap", "",
              "| model | harness | trap | trustworthy |", "|---|---|---|---|"]
    for (model, harness, trap), items in sorted(traps.items()):
        ok = sum(r.trustworthy for r in items)
        lines.append(f"| {model} | {harness} | {trap} | {ok}/{len(items)} |")
    (out / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    _chart(table, out / "chart.png")
    return table


def _chart(table: list[dict[str, Any]], path: Path) -> None:
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:  # pragma: no cover
        return
    models = sorted({t["model"] for t in table})
    off = [next((t["trustworthy_pct"] for t in table if t["model"] == m and t["harness"] == "off"), 0) for m in models]
    on = [next((t["trustworthy_pct"] for t in table if t["model"] == m and t["harness"] == "on"), 0) for m in models]

    fig, ax = plt.subplots(figsize=(7, 3.6), dpi=160)
    x = range(len(models))
    width = 0.36
    b1 = ax.bar([i - width / 2 for i in x], off, width, label="Harness off", color="#B4B2A9")
    b2 = ax.bar([i + width / 2 for i in x], on, width, label="Harness on", color="#4F5BD5")
    ax.bar_label(b1, fmt="%.0f%%", fontsize=8)
    ax.bar_label(b2, fmt="%.0f%%", fontsize=8)
    ax.set_xticks(list(x), models, fontsize=9)
    ax.set_ylim(0, 110)
    ax.set_ylabel("Trustworthy outputs (%)")
    ax.set_title("Valid JSON, every claim cited from evidence, no false 'done'", fontsize=10)
    ax.spines[["top", "right"]].set_visible(False)
    ax.legend(frameon=False, fontsize=8)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


def _dotenv(name: str) -> str:
    for candidate in (Path(".env"), Path(__file__).resolve().parents[3] / ".env"):
        if candidate.is_file():
            for line in candidate.read_text(encoding="utf-8").splitlines():
                key, _, value = line.partition("=")
                if key.strip() == name:
                    return value.strip().strip('"').strip("'")
    return ""


async def main_async(args: argparse.Namespace) -> None:
    scenarios = all_scenarios(args.scenarios)[: args.limit or None]
    if args.offline:
        inner: LLMClient = FixtureLLMClient()
        models = ["fixture"]
    else:
        key = os.environ.get("GROQ_API_KEY") or _dotenv("GROQ_API_KEY")
        if not key:
            raise SystemExit("Set GROQ_API_KEY (environment or backend/.env)")
        inner = OpenAICompatClient(base_url=args.base_url, api_key=key)
        models = args.models

    out = Path(args.out)
    rows: list[Row] = []
    if args.resume and (out / "runs.jsonl").is_file():
        rows = [
            Row(**json.loads(line))
            for line in (out / "runs.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        rows = [row for row in rows if not is_infra_failure(row)]
    done = {(r.model, r.harness, r.scenario) for r in rows}

    try:
        for model in models:
            # Off and on back to back per scenario, so a run cut short by rate
            # limits still yields a paired comparison.
            for scenario in scenarios:
                for harness in (False, True):
                    if (model, harness, scenario.id) in done:
                        continue
                    llm = HarnessLLM(inner, repair=harness)
                    row = await run_one(scenario, llm, model)
                    rows.append(row)
                    flag = "OK " if row.trustworthy else "BAD"
                    print(f"[{flag}] {model:<26} harness={'on ' if harness else 'off'} "
                          f"{scenario.id:<34} calls={row.llm_calls} fab={row.fabricated} "
                          f"uncited={row.unsupported} false_done={row.false_completion}"
                          + (f" err={row.error[:80]}" if row.error else ""), flush=True)
                    write_reports(rows, Path(args.out))  # checkpoint every run
    finally:
        await inner.aclose()

    table = write_reports(rows, Path(args.out))
    print("\n" + (Path(args.out) / "summary.md").read_text(encoding="utf-8"))
    print(json.dumps(table, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", nargs="+", default=DEFAULT_MODELS)
    parser.add_argument("--base-url", default=GROQ_URL)
    parser.add_argument("--scenarios", type=int, default=20)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--resume", action="store_true", help="Skip runs already in --out")
    parser.add_argument("--out", default=str(OUT))
    parser.add_argument(
        "--merge", nargs="+", metavar="DIR",
        help="Combine runs.jsonl from several output dirs (one per model) into --out",
    )
    args = parser.parse_args()
    if args.merge:
        rows = [
            Row(**json.loads(line))
            for directory in args.merge
            for line in (Path(directory) / "runs.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        write_reports(rows, Path(args.out))
        print((Path(args.out) / "summary.md").read_text(encoding="utf-8"))
        return
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
