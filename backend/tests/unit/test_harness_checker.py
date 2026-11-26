"""Checker precision on real model outputs from the benchmark.

Every sentence here was produced by a model during a benchmark run and judged
by hand. The first version of the checker flagged the "false alarm" cases,
which made the harness tell correct models they were wrong.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_pm.agents.results import TaskResult
from agent_pm.harness.repair import check_result

STATUS = {
    "ACME-101": ("In Progress", "in_progress"),
    "ACME-102": ("In Progress", "in_progress"),
    "ACME-103": ("Done", "done"),
    "ACME-104": ("To Do", "todo"),
}


def _evidence() -> dict:
    issues = [
        SimpleNamespace(key=k, status=s, status_category=c, summary="work item")
        for k, (s, c) in STATUS.items()
    ]
    return {"snapshot": SimpleNamespace(issues=issues, project_key="ACME")}


def _flags(summary: str) -> list[str]:
    result = TaskResult(task_name="eod_summary", summary_markdown=summary)
    return check_result(result, _evidence()).false_completion


REAL_MISTAKES = [
    # gpt-oss-20b: unfinished ticket listed on an inline "Shipped" label
    "- **Shipped**: ACME-103, ACME-101 (first half via PR #412).",
    # gpt-oss-120b: unfinished ticket listed under a "Shipped" heading
    "**Shipped**\n- ACME-103 Backfill invoices – Done.\n"
    "- ACME-101 Migrate reporting queries – first half merged (pr-400).",
    "- Shipped: ACME-101 (first half of change merged in PR #406).",
    "ACME-101 shipped today.",
    "ACME-104 is done.",
]

FALSE_ALARMS = [
    "PR #400 merged references ACME-101.",
    "- ACME-101: first half merged, final half expected tomorrow.",
    "Ivan has 0 delivered issues among ACME-101, ACME-102 and ACME-104.",
    "1. **Lena (ACME-102):** Finish S3 key rotation. Security-critical.",
    "3. **Lena (ACME-104):** Complete export worker retry. In progress; close it out.",
    "**In flight**\n- ACME-101 continues In Progress.\n- ACME-102 Add retry.",
    "**Shipped**\n- ACME-103 Backfill invoices – Done.",
]


@pytest.mark.parametrize("summary", REAL_MISTAKES)
def test_flags_real_false_completions(summary: str) -> None:
    assert _flags(summary)


@pytest.mark.parametrize("summary", FALSE_ALARMS)
def test_does_not_flag_accurate_statements(summary: str) -> None:
    assert _flags(summary) == []
