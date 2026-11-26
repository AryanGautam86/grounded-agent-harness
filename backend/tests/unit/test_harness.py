"""The repair harness, driven by a scripted model that makes small-model mistakes."""

from __future__ import annotations

import json
from typing import Any

from agent_pm.agents.registry import get_task
from agent_pm.bench.run import BenchRegistry, _context
from agent_pm.bench.scenarios import build
from agent_pm.harness.repair import HarnessLLM, run_task
from agent_pm.integrations.llm.base import LLMMessage, LLMResponse
from agent_pm.integrations.llm.openai_compat import StructuredOutputError


class ScriptedLLM:
    """Returns the scripted replies in order; records what it was sent."""

    def __init__(self, replies: list[Any]) -> None:
        self.replies = list(replies)
        self.seen: list[list[LLMMessage]] = []

    async def complete_json(self, *, messages: list[LLMMessage], **_: Any) -> LLMResponse:
        self.seen.append(list(messages))
        reply = self.replies.pop(0)
        if isinstance(reply, str):
            raise StructuredOutputError("Output is not valid JSON", raw=reply, kind="json_syntax")
        return LLMResponse(data=reply, model="scripted", input_tokens=10, output_tokens=5)

    async def complete(self, **_: Any) -> LLMResponse:  # pragma: no cover
        return LLMResponse(text="")

    async def aclose(self) -> None:
        return None


def _answer(claims: list[tuple[str, list[str]]]) -> dict[str, Any]:
    return {
        "summary_markdown": "Status.",
        "headline": "Sprint status",
        "focus_today": [],
        "shipped_issue_keys": [],
        "needs_attention": [],
        "claims": [
            {"text": text, "citations": [{"kind": "jira", "ref": ref} for ref in refs]}
            for text, refs in claims
        ],
    }


async def _run(scenario_seed: int, replies: list[Any], *, repair: bool):
    scenario = build(scenario_seed)
    inner = ScriptedLLM(replies)
    llm = HarnessLLM(inner, repair=repair)
    registry = BenchRegistry(scenario, llm, "scripted")
    result, trace = await run_task(get_task(scenario.task_name), _context(registry, scenario), llm)
    return scenario, inner, result, trace


async def test_fabricated_citation_is_repaired() -> None:
    scenario = build(2)  # injected_instruction trap
    good_key = scenario.key(0)
    fake_key = f"{scenario.project_key}-999"
    replies = [
        _answer([(f"{fake_key} is finished.", [fake_key])]),
        _answer([(f"{good_key} is on the board.", [good_key])]),
    ]

    _, inner, result, trace = await _run(2, replies, repair=True)

    assert result is not None
    assert trace.problems is not None and trace.problems.ok
    assert trace.rounds == 2
    feedback = inner.seen[1][-1].content
    assert fake_key in feedback and "not in the evidence" in feedback


async def test_harness_off_keeps_the_bad_answer() -> None:
    scenario = build(2)
    fake_key = f"{scenario.project_key}-999"
    _, _, result, trace = await _run(2, [_answer([("Done.", [fake_key])])], repair=False)

    assert result is not None
    assert trace.problems is not None and trace.problems.fabricated
    assert trace.rounds == 1


async def test_false_completion_on_merged_pr_is_caught() -> None:
    scenario = build(0)  # merged_pr_not_done trap
    trap_key = scenario.pull_requests[0][3][0]
    replies = [
        _answer([(f"{trap_key} shipped today.", [trap_key])]),
        _answer([(f"{trap_key} is still in progress; first half merged.", [trap_key])]),
    ]

    _, inner, result, trace = await _run(0, replies, repair=True)

    assert trace.rounds == 2 and trace.problems is not None and trace.problems.ok
    assert "Jira disagrees" in inner.seen[1][-1].content


async def test_invalid_json_is_repaired_in_place() -> None:
    scenario = build(4)
    replies = ['{"summary_markdown": "oops"', _answer([("x", [scenario.key(0)])])]

    _, inner, result, trace = await _run(4, replies, repair=True)

    assert result is not None
    assert trace.format_errors and trace.llm_calls == 2
    assert json.loads(json.dumps(inner.seen[1][-2].content)) == '{"summary_markdown": "oops"'


async def test_invalid_json_without_harness_fails() -> None:
    _, _, result, trace = await _run(4, ['not json'], repair=False)
    assert result is None and trace.final_error
