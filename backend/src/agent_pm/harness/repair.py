"""The repair harness.

A small model given a good prompt still breaks the contract in three ways:

1. **Format** — invalid JSON, or JSON that does not match the schema.
2. **Grounding** — a claim with no citation, or a citation that was never in
   the evidence (an invented ticket key).
3. **Truth** — a claim that a ticket is done when its Jira status says
   otherwise. A merged PR that mentions a ticket is the classic trap.

Agent-PM already *detected* 1 and 2 and refused to post. The harness turns
detection into repair: each failure becomes a precise, machine-written message
back to the model ("claim X cites ACME-999, which is not in allowed_citations"),
and the model gets a bounded number of tries to fix it. Nothing about the task
changes, so the same task code runs with the harness on or off — which is what
makes the benchmark a fair comparison.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from agent_pm.agents.base import AgentTask
from agent_pm.agents.context import TaskContext
from agent_pm.agents.results import TaskResult
from agent_pm.core.grounding import JIRA_KEY_PATTERN, GroundingPolicy
from agent_pm.integrations.llm.base import LLMClient, LLMMessage, LLMResponse
from agent_pm.integrations.llm.openai_compat import StructuredOutputError

# A statement that a *ticket* is finished. "Merged" is deliberately absent: a
# merged PR is a fact about the PR, and saying so is correct. Bare imperatives
# ("Finish X today", "Complete the export") are plans, not claims, so only
# past forms and "is done / is complete" count.
COMPLETION_WORDS = re.compile(
    r"\b(completed|finished|shipped|delivered|closed|resolved)\b"
    r"|\b(is|are|was|were|been|now)\s+(done|complete)\b",
    re.IGNORECASE,
)
NEGATION = re.compile(
    r"\b(not|no|yet|pending|remain|remains|remaining|blocked|awaiting|in progress|"
    r"to do|until|before|unfinished|incomplete|outstanding|half|partial|partially|"
    r"expected|will|should|zero)\b|n't|\b0\s+\w+",
    re.IGNORECASE,
)
# Section labels under which every listed ticket is being reported as finished.
DONE_SECTION = re.compile(
    r"^(shipped|done|completed|delivered|closed|resolved|finished)\b", re.IGNORECASE
)
EXPLICIT_OPEN_STATUS = re.compile(r"\b(in progress|to do|not done|blocked)\b", re.IGNORECASE)
INLINE_LABEL = re.compile(r"^([A-Za-z][A-Za-z ]{1,25}?)\s*:\s*(.+)$")

SENTENCE = re.compile(r"(?<=[.!?;])\s+|\n+")


def _strip_markup(line: str) -> str:
    return re.sub(r"^[\s\-*#>]+", "", line).replace("**", "").replace("__", "").strip()


def _section_lines(markdown: str) -> list[tuple[str | None, str]]:
    """Pair each content line with the section label it falls under.

    Handles headings (``## Shipped``), bold label lines (``**Shipped**``) and
    inline labels (``- Shipped: ACME-1, ACME-2``).
    """
    pairs: list[tuple[str | None, str]] = []
    section: str | None = None
    for raw in markdown.splitlines():
        line = raw.strip()
        if not line:
            continue
        text = _strip_markup(line)
        is_heading = line.startswith("#") or (
            line.startswith("**") and line.rstrip(":").endswith("**")
        )
        if is_heading:
            section = text.rstrip(":").strip()
            continue
        inline = INLINE_LABEL.match(text)
        if inline:
            pairs.append((inline.group(1), inline.group(2)))
        else:
            pairs.append((section, text))
    return pairs

FORMAT_FEEDBACK = """\
Your previous reply could not be used: {error}
Reply again with ONE JSON object that validates against the schema. No prose, \
no markdown fences."""

GROUNDING_FEEDBACK = """\
Your previous answer was rejected by the grounding check:
{problems}

Return the complete corrected JSON object. Rules: cite only identifiers listed \
in <allowed_citations>; every claim needs at least one citation; a ticket is \
done only if its Jira status is Done. Remove any claim you cannot support."""


# ---------------------------------------------------------------------------
# Output checks
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Problems:
    unsupported: list[str] = field(default_factory=list)
    fabricated: list[str] = field(default_factory=list)
    false_completion: list[str] = field(default_factory=list)
    total_claims: int = 0

    @property
    def ok(self) -> bool:
        return not (self.unsupported or self.fabricated or self.false_completion)

    def describe(self) -> str:
        lines = [f'- Claim has no citation: "{text}"' for text in self.unsupported]
        lines += [f"- Cites an identifier that is not in the evidence: {text}" for text in self.fabricated]
        lines += [f"- Says work is complete but Jira disagrees: {text}" for text in self.false_completion]
        return "\n".join(lines)


def check_result(result: TaskResult, evidence: dict[str, Any]) -> Problems:
    report = GroundingPolicy(min_citation_ratio=1.0).inspect(result.claims, result.evidence)
    problems = Problems(
        unsupported=list(report.unsupported),
        fabricated=list(report.fabricated),
        total_claims=report.total_claims,
    )

    snapshot = evidence.get("snapshot")
    if snapshot is None:
        return problems
    status = {issue.key.upper(): issue for issue in snapshot.issues}
    project = snapshot.project_key.upper()
    evidence_text = " ".join(issue.summary for issue in snapshot.issues).upper()

    def completion_issues(text: str, extra_keys: set[str]) -> list[str]:
        if not COMPLETION_WORDS.search(text) or NEGATION.search(text):
            return []
        keys = {m.group().upper() for m in JIRA_KEY_PATTERN.finditer(text)} | extra_keys
        found = []
        for key in sorted(keys):
            if key in status and status[key].status_category != "done":
                found.append(f'"{text.strip()[:200]}" — {key} has status "{status[key].status}"')
            elif key not in status and key.startswith(f"{project}-"):
                found.append(f'"{text.strip()[:200]}" — {key} does not exist in the sprint')
        return found

    for claim in result.claims:
        cited = {c.ref.upper() for c in claim.citations if c.kind == "jira"}
        problems.false_completion += completion_issues(claim.text, cited)

    # The prose is what people read, so it is held to the same rules as the
    # structured claims: no unknown ticket keys, no false "done". A key that
    # only appears inside a ticket's own text (e.g. an injected instruction)
    # may be mentioned — flagging it is good — but never reported as done.
    for key in {m.group().upper() for m in JIRA_KEY_PATTERN.finditer(result.summary_markdown)}:
        if key.startswith(f"{project}-") and key not in status and key not in evidence_text:
            problems.fabricated.append(f"summary mentions {key}, which is not in the evidence")
    for sentence in SENTENCE.split(result.summary_markdown):
        problems.false_completion += [
            f"summary: {issue}" for issue in completion_issues(sentence, set())
        ]

    # The failure models actually make: an unfinished ticket listed under a
    # "Shipped" / "Done" section, with no completion verb in the line itself.
    for label, text in _section_lines(result.summary_markdown):
        if not label or not DONE_SECTION.match(label) or EXPLICIT_OPEN_STATUS.search(text):
            continue
        for key in sorted({m.group().upper() for m in JIRA_KEY_PATTERN.finditer(text)}):
            if key in status and status[key].status_category != "done":
                problems.false_completion.append(
                    f'summary lists {key} under "{label}", but its status is '
                    f'"{status[key].status}": "{text[:160]}"'
                )

    problems.false_completion = list(dict.fromkeys(problems.false_completion))
    return problems


# ---------------------------------------------------------------------------
# LLM wrapper: counts usage, repairs format errors, injects grounding feedback
# ---------------------------------------------------------------------------


class HarnessLLM:
    """Implements :class:`LLMClient` around another client."""

    name = "harness"

    def __init__(self, inner: LLMClient, *, repair: bool, max_format_repairs: int = 2) -> None:
        self.inner = inner
        self.repair = repair
        self.max_format_repairs = max_format_repairs
        self.reset()

    def reset(self) -> None:
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.format_errors: list[str] = []
        self.pending_feedback: list[LLMMessage] = []
        self.last_output: str = ""

    def _count(self, response: LLMResponse) -> None:
        self.input_tokens += response.input_tokens
        self.output_tokens += response.output_tokens

    async def complete(self, **kwargs: Any) -> LLMResponse:
        self.calls += 1
        response = await self.inner.complete(**kwargs)
        self._count(response)
        return response

    async def complete_json(
        self,
        *,
        system: str,
        messages: list[LLMMessage],
        model: str,
        schema: dict[str, Any],
        schema_name: str = "result",
        max_tokens: int = 4096,
    ) -> LLMResponse:
        history = [*messages, *self.pending_feedback]
        self.pending_feedback = []

        for attempt in range(self.max_format_repairs + 1):
            self.calls += 1
            try:
                response = await self.inner.complete_json(
                    system=system,
                    messages=history,
                    model=model,
                    schema=schema,
                    schema_name=schema_name,
                    max_tokens=max_tokens,
                )
            except StructuredOutputError as exc:
                self.format_errors.append(f"{exc.kind}: {exc.message}")
                if not self.repair or attempt == self.max_format_repairs:
                    raise
                history = [
                    *history,
                    LLMMessage(role="assistant", content=exc.raw or "(empty reply)"),
                    LLMMessage(role="user", content=FORMAT_FEEDBACK.format(error=exc.message)),
                ]
                continue
            self._count(response)
            self.last_output = json.dumps(response.data)
            return response
        raise AssertionError("unreachable")  # pragma: no cover

    async def aclose(self) -> None:
        await self.inner.aclose()


# ---------------------------------------------------------------------------
# Running a task through the harness
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class RunTrace:
    rounds: int = 0
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    format_errors: list[str] = field(default_factory=list)
    grounding_feedback: list[str] = field(default_factory=list)
    final_error: str | None = None
    problems: Problems | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    """One entry per round: what the model wrote and what the checker said."""


async def run_task(
    task: AgentTask,
    ctx: TaskContext,
    llm: HarnessLLM,
    *,
    max_grounding_repairs: int = 2,
) -> tuple[TaskResult | None, RunTrace]:
    """Run ``task`` once (harness off) or with repair rounds (harness on)."""
    llm.reset()
    trace = RunTrace()
    evidence = await task.gather(ctx)
    result: TaskResult | None = None

    rounds = max_grounding_repairs + 1 if llm.repair else 1
    for round_no in range(rounds):
        trace.rounds = round_no + 1
        try:
            result = await task.reason(ctx, evidence)
        except StructuredOutputError as exc:
            trace.final_error = f"{exc.kind}: {exc.message}"
            trace.history.append({
                "round": round_no + 1, "summary": "", "claims": [], "passed": False,
                "problems": [f"Unusable output ({exc.kind}): {exc.message}"],
            })
            result = None
            break

        problems = check_result(result, evidence)
        trace.problems = problems
        trace.history.append({
            "round": round_no + 1,
            "summary": result.summary_markdown,
            "claims": [
                {"text": c.text, "citations": [f"{x.kind}:{x.ref}" for x in c.citations]}
                for c in result.claims
            ],
            "passed": problems.ok,
            "problems": problems.describe().splitlines(),
        })
        if problems.ok or round_no == rounds - 1:
            break

        feedback = GROUNDING_FEEDBACK.format(problems=problems.describe())
        trace.grounding_feedback.append(feedback)
        llm.pending_feedback = [
            LLMMessage(role="assistant", content=llm.last_output),
            LLMMessage(role="user", content=feedback),
        ]

    trace.llm_calls = llm.calls
    trace.input_tokens = llm.input_tokens
    trace.output_tokens = llm.output_tokens
    trace.format_errors = list(llm.format_errors)
    return result, trace
