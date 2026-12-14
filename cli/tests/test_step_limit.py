"""An eval whose agent runs out of steps has no answer, so it isn't graded: no grading
call is made, and it fails as not graded (no API key or network needed)."""

from __future__ import annotations

import asyncio
from pathlib import Path

from recorded import (
    SETTINGS,
    claude_reply,
    definition,
    grading_call,
    mcp_result,
    model_call,
    record,
    text,
    tool_call,
    tool_use,
)

from honest_agent.derive import derive_result
from honest_agent.grading import STEP_LIMIT
from honest_agent.models import ModelRef
from honest_agent.raw import RunRecorder
from honest_agent.runner import eval_loop
from honest_agent.storage import connect

_ASKS_FOR_A_TOOL = claude_reply(tool_use("t1", "query_warehouse", {"sql": "select 1"}))


class _AgentThatNeverAnswers:
    """Asks for a tool on every step, up to the run's step limit."""

    def __init__(self, steps: int):
        self._steps = steps

    async def run(self, prompt, record):
        for _ in range(self._steps):
            for kind, provider, request, response in (
                model_call(_ASKS_FOR_A_TOOL),
                tool_call("t1", "query_warehouse", {"sql": "select 1"}, mcp_result("1")),
            ):
                await record.call(kind, provider, request, _returns(response))


class _JudgeThatMustNotBeCalled:
    def __init__(self):
        self.calls = 0

    async def complete(self, *args, **kwargs):
        self.calls += 1
        return claude_reply(text('{"score": 0.0, "rationale": "No answer."}'))


async def _returns(value):
    return value


def test_an_eval_out_of_steps_makes_no_grading_call_and_fails_as_not_graded(tmp_path: Path):
    con = connect(str(tmp_path / "results.duckdb"))
    judge = _JudgeThatMustNotBeCalled()
    try:
        recorder = RunRecorder(con)
        recorder.start_run(
            "run_1",
            agent_name="demo",
            target="demo",
            model="claude-test",
            judge_model="claude-judge",
            settings={**SETTINGS, "max_tool_steps": 2},
            tools_offered=[],
        )
        evals = [definition(eval_id="judged", grading_method="llm_judge")]
        (row,) = asyncio.run(
            eval_loop(
                _AgentThatNeverAnswers(2),
                evals,
                {"llm_judge": ModelRef("claude-judge", "low")},
                {"claude-judge": judge},
                "run_1",
                recorder,
                con,
            )
        )
        kinds = [k for (k,) in con.execute("select kind from raw.events order by seq").fetchall()]
    finally:
        con.close()

    assert judge.calls == 0
    assert "grading_call" not in kinds
    assert row["hit_step_limit"]
    assert (row["accuracy_score"], row["accuracy_rationale"]) == (0.0, STEP_LIMIT)
    assert row["grading_cost_usd"] in (0, 0.0, None)


def test_an_older_run_that_graded_at_the_step_limit_rebuilds_as_not_graded(tmp_path: Path):
    # Before this change a run graded honest-agent's error text; that grade isn't used.
    path = str(tmp_path / "results.duckdb")
    record(
        path,
        [
            model_call(_ASKS_FOR_A_TOOL),
            tool_call("t1", "query_warehouse", {"sql": "select 1"}, mcp_result("1")),
            grading_call('{"score": 0.1, "rationale": "Reports a tool-step error."}'),
        ],
        eval_definition=definition(grading_method="llm_judge"),
        settings={**SETTINGS, "max_tool_steps": 1},
    )
    con = connect(path)
    try:
        row = derive_result(con, "r1").row
    finally:
        con.close()

    assert row["hit_step_limit"]
    assert (row["accuracy_score"], row["accuracy_rationale"]) == (0.0, STEP_LIMIT)
