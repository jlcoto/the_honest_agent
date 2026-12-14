"""Covers the CLI commands that need no model or MCP server: `logs` and `rebuild` read
and re-derive raw records built through the real recorder (tests/recorded.py), and
the run loop is driven by a scripted agent and judge."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from recorded import claude_reply, definition, mcp_result, model_call, record, text, tool_call, tool_use

import honest_agent.cli as cli_mod
from honest_agent.cli import main
from honest_agent.grading import UNREADABLE_REPLY
from honest_agent.models import ModelRef
from honest_agent.raw import RunRecorder, read_records
from honest_agent.runner import eval_loop, failure_summary, grader_shown, resolve_agent_name
from honest_agent.sql_guard import TIMED_OUT
from honest_agent.storage import connect, read_all_results, read_traces, write_run_results
from honest_agent.thresholds import EVAL_ERROR, failing_rows

SQL = "select count(*) from agent_quiz_demo.public.orders"


def test_logs_prints_each_recorded_call_as_stored(tmp_path: Path, in_tmp_dir):
    path = str(tmp_path / "results.duckdb")
    record(
        path,
        [
            model_call(claude_reply(tool_use("t1", "query_warehouse", {"sql": SQL}))),
            tool_call("t1", "query_warehouse", {"sql": SQL}, {"content": [text("2297")], "isError": False}),
            model_call(claude_reply(text("2297"))),
        ],
    )

    result = CliRunner().invoke(main, ["logs", "--results-path", path])

    assert result.exit_code == 0, result.output
    assert "=== eval q1 (run run_1, result r1) ===" in result.output
    assert "--- #0 model_call (anthropic)" in result.output
    assert "--- #1 tool_call (mcp)" in result.output
    assert '"stop_reason": "tool_use"' in result.output
    assert "Accuracy" not in result.output  # scores live in the report


def test_logs_never_prints_raw_control_characters(tmp_path: Path):
    """Text from models and tools can carry terminal escape codes (a clipboard write, a
    screen rewrite); logs shows them escaped (as JSON does), so the terminal doesn't act on them."""
    path = str(tmp_path / "results.duckdb")
    planted = "2297\x1b]52;c;ZWNobyBoaQ==\x07\r\x9b2J"
    record(path, [model_call(claude_reply(text(planted)))])

    output = CliRunner().invoke(main, ["logs", "--results-path", path]).output

    assert "\\u001b]52" in output
    assert not any(char in output for char in "\x1b\x07\r\x9b")


def test_logs_json_prints_the_records_as_stored(tmp_path: Path):
    path = str(tmp_path / "results.duckdb")
    record(path, [model_call(claude_reply(text("4")))])

    result = CliRunner().invoke(main, ["logs", "--results-path", path, "--json"])

    (rec,) = json.loads(result.output)
    assert json.loads(rec["events"][0]["response"])["content"] == [text("4")]


def test_logs_for_results_recorded_before_the_raw_layer_points_to_the_report(tmp_path: Path):
    path = str(tmp_path / "results.duckdb")
    write_run_results(path, "run_1", [{"result_id": "r1", "run_id": "run_1", "eval_id": "q1", "sql_calls": []}])

    result = CliRunner().invoke(main, ["logs", "--results-path", path])

    assert "before honest-agent kept raw records" in result.output


def test_logs_reports_no_matching_logs(in_tmp_dir):
    result = CliRunner().invoke(main, ["logs", "--results-path", "results.duckdb"])

    assert result.exit_code == 0, result.output
    assert "No matching logs found." in result.output


def test_rebuild_re_derives_past_results_from_their_raw_record(tmp_path: Path):
    path = str(tmp_path / "results.duckdb")
    record(path, [model_call(claude_reply(text("4")))])
    # A stale derived row, as if scored by older rules.
    write_run_results(path, "run_1", [{"result_id": "r1", "run_id": "run_1", "eval_id": "q1", "accuracy_score": 0.0}])

    result = CliRunner().invoke(main, ["rebuild", "--results-path", path])

    assert result.exit_code == 0, result.output
    assert "Rebuilt 1 result(s) from 1 run(s)" in result.output
    (row,) = read_all_results(path)
    assert (row["accuracy_score"], row["agent_answer"]) == (1.0, "4")
    assert json.loads(read_traces(path)[0]["agent_trace"])[-1] == {"role": "assistant", "content": [text("4")]}


def test_rebuild_leaves_results_without_a_raw_record_alone(tmp_path: Path):
    path = str(tmp_path / "results.duckdb")
    record(path, [model_call(claude_reply(text("4")))])
    write_run_results(
        path, "old_run", [{"result_id": "old", "run_id": "old_run", "eval_id": "q1", "accuracy_score": 0.5}]
    )

    CliRunner().invoke(main, ["rebuild", "--results-path", path])

    by_id = {r["result_id"]: r for r in read_all_results(path)}
    assert by_id["old"]["accuracy_score"] == 0.5


def test_version_prints_the_installed_version():
    result = CliRunner().invoke(main, ["--version"])

    assert result.exit_code == 0, result.output
    assert result.output.startswith("honest-agent, version ")


def test_agent_name_defaults_to_the_mcp_server_name():
    from types import SimpleNamespace

    connected = SimpleNamespace(server_info=SimpleNamespace(name="mcp-server-motherduck"))
    assert resolve_agent_name(None, connected) == "mcp-server-motherduck"
    assert resolve_agent_name("motherduck", connected) == "motherduck"


def _run_capturing_mcp_target(fake_run, args: list[str], env: dict[str, str]):
    Path("evals").mkdir()
    result = CliRunner().invoke(main, ["run", "--evals-dir", "evals", *args], env={"ANTHROPIC_API_KEY": "test", **env})
    return result, {"mcp_command": fake_run.get("mcp_command"), "mcp_url": fake_run.get("mcp_url")}


def test_explicit_mcp_command_overrides_mcp_url_from_env(fake_run, in_tmp_dir):
    result, target = _run_capturing_mcp_target(
        fake_run, ["--mcp-command", "uvx mcp-server-motherduck"], {"MCP_URL": "https://remote/mcp"}
    )

    assert result.exit_code == 0, result.output
    assert target == {"mcp_command": "uvx mcp-server-motherduck", "mcp_url": None}


def test_explicit_mcp_url_overrides_mcp_command_from_env(fake_run, in_tmp_dir):
    result, target = _run_capturing_mcp_target(
        fake_run, ["--mcp-url", "https://remote/mcp"], {"MCP_COMMAND": "python server.py"}
    )

    assert result.exit_code == 0, result.output
    assert target == {"mcp_command": None, "mcp_url": "https://remote/mcp"}


def test_both_mcp_flags_given_explicitly_is_an_error(fake_run, in_tmp_dir):
    result, _ = _run_capturing_mcp_target(
        fake_run, ["--mcp-command", "python server.py", "--mcp-url", "https://remote/mcp"], {}
    )

    assert result.exit_code != 0
    assert "not both" in result.output


def test_both_mcp_targets_only_in_env_is_an_error(fake_run, in_tmp_dir):
    result, _ = _run_capturing_mcp_target(
        fake_run, [], {"MCP_COMMAND": "python server.py", "MCP_URL": "https://remote/mcp"}
    )

    assert result.exit_code != 0
    assert "Pass --mcp-command or --mcp-url to choose one" in result.output


def test_duplicate_eval_id_is_a_clean_cli_error(in_tmp_dir):
    Path("evals").mkdir()
    Path("evals/a.yml").write_text(
        "evals:\n  - id: q_dup\n    prompt: one\n    expected_answer: '1'\n"
        "  - id: q_dup\n    prompt: two\n    expected_answer: '2'\n"
    )
    result = CliRunner().invoke(
        main,
        ["run", "--evals-dir", "evals", "--mcp-command", "python server.py"],
        env={"ANTHROPIC_API_KEY": "test"},
    )

    assert result.exit_code == 1
    assert "Error: Duplicate eval id 'q_dup' in a.yml (lines 2 and 5)" in result.output
    assert "Traceback" not in result.output


def _run_capturing_models(fake_run, args: list[str]):
    Path("evals").mkdir()
    result = CliRunner().invoke(
        main,
        ["run", "--evals-dir", "evals", "--mcp-command", "python server.py", *args],
        env={
            "ANTHROPIC_API_KEY": "test",
            "HONEST_AGENT_GRADING_MODEL": "",
            "HONEST_AGENT_EFFORT": "",
            "HONEST_AGENT_GRADING_EFFORT": "",
        },
    )
    assert result.exit_code == 0, result.output
    fake_run["output"] = result.output
    graders = fake_run["graders"]
    assert graders["extract_match"] == graders["llm_judge"]  # one --grading-model sets both methods
    return {"model": fake_run["model"], "grading_model": graders["llm_judge"]}


def test_the_default_grading_model_is_a_stronger_one_at_low_effort(fake_run, in_tmp_dir):
    assert _run_capturing_models(fake_run, ["--model", "claude-haiku-5-5"]) == {
        "model": "claude-haiku-5-5",
        "grading_model": "claude-sonnet-5-5",
    }
    assert (fake_run["effort"], fake_run["grading_effort"]) == (None, "low")
    assert (
        "No --grading-model given; using claude-sonnet-5-5 (low effort), the default for Anthropic agents."
        in fake_run["output"]
    )
    assert "WARNING" not in fake_run["output"]


def test_a_chosen_grading_model_also_runs_at_low_effort(fake_run, in_tmp_dir):
    _run_capturing_models(fake_run, ["--model", "claude-haiku-5-5", "--grading-model", "claude-opus-5-5"])

    assert fake_run["grading_effort"] == "low"
    assert "No --grading-model given" not in fake_run["output"]


def test_the_default_grading_effort_skips_a_model_that_takes_none(fake_run, in_tmp_dir):
    Path("evals").mkdir()
    result = CliRunner().invoke(
        main,
        ["run", "--evals-dir", "evals", "--mcp-command", "x", "--model", "gpt-5.4-mini", "--grading-model", "gpt-4o"],
        env={"OPENAI_API_KEY": "test", "HONEST_AGENT_GRADING_EFFORT": ""},
    )

    # Not an error, unlike an effort set for it: low is only the default, and gpt-4o gets none.
    assert result.exit_code == 0, result.output
    assert fake_run["grading_effort"] is None
    assert grader_shown(fake_run["grader_refs"]["llm_judge"]) == "gpt-4o"


def test_efforts_can_be_set_for_both_models(fake_run, in_tmp_dir):
    _run_capturing_models(
        fake_run,
        [
            "--model",
            "claude-haiku-5-5",
            "--effort",
            "HIGH",
            "--grading-model",
            "claude-opus-5-5",
            "--grading-effort",
            "medium",
        ],
    )

    assert (fake_run["effort"], fake_run["grading_effort"]) == ("high", "medium")


def test_an_agent_grading_itself_gets_a_warning(fake_run, in_tmp_dir):
    # The default judge for a Claude agent is claude-sonnet-5-5, so this agent grades itself.
    _run_capturing_models(fake_run, ["--model", "claude-sonnet-5-5"])

    assert fake_run["graders"]["llm_judge"] == "claude-sonnet-5-5"
    assert "WARNING: The agent and the grading model are both claude-sonnet-5-5." in fake_run["output"]
    assert "#choosing-the-grading-model" in fake_run["output"]


def test_an_effort_for_a_model_that_rejects_it_stops_the_run(fake_run, in_tmp_dir):
    Path("evals").mkdir()
    result = CliRunner().invoke(
        main,
        ["run", "--evals-dir", "evals", "--mcp-command", "x", "--model", "claude-haiku-4-5", "--effort", "low"],
        env={"ANTHROPIC_API_KEY": "test", "HONEST_AGENT_GRADING_EFFORT": ""},
    )

    assert result.exit_code != 0
    assert "claude-haiku-4-5 doesn't accept an effort setting, but effort is low" in result.output
    assert not fake_run


def test_grading_model_can_differ_from_the_agent_model(fake_run, in_tmp_dir):
    models = _run_capturing_models(fake_run, ["--model", "claude-sonnet-5", "--grading-model", "claude-haiku-4-5"])

    assert models == {"model": "claude-sonnet-5", "grading_model": "claude-haiku-4-5"}


@pytest.mark.parametrize(("failures", "exit_code"), [(0, 0), (2, 1)])
def test_run_exits_1_when_an_eval_falls_below_its_threshold(monkeypatch, in_tmp_dir, failures, exit_code):
    async def fake_run_evals(**settings):
        return failures

    monkeypatch.setattr(cli_mod, "run_evals", fake_run_evals)
    Path("evals").mkdir()

    result = CliRunner().invoke(
        main, ["run", "--evals-dir", "evals", "--mcp-url", "https://remote/mcp"], env={"ANTHROPIC_API_KEY": "test"}
    )

    assert result.exit_code == exit_code, result.output


class _ScriptedAgent:
    """An agent that makes exactly these calls through the recorder, as a real runner does."""

    def __init__(self, calls: list[tuple]):
        self._calls = calls

    async def run(self, prompt, record):
        for kind, provider, request, response in self._calls:
            await record.call(kind, provider, request, _returns(response))


class _ScriptedJudge:
    def __init__(self, reply: str):
        self._reply = reply

    async def complete(self, prompt, model, max_tokens, schema, effort=None):
        self.efforts = [*getattr(self, "efforts", []), effort]
        return claude_reply(text(self._reply))


async def _returns(value):
    return value


# Both grading methods graded by one model, as `--grading-model claude-judge` would set.
_GRADERS = {"extract_match": ModelRef("claude-judge"), "llm_judge": ModelRef("claude-judge")}


def _run_loop(path: str, agent, judge, definitions, prices: dict | None = None) -> list[dict]:
    con = connect(path)
    try:
        recorder = RunRecorder(con)
        recorder.start_run(
            "run_1",
            agent_name="demo",
            target="demo",
            model="claude-test",
            judge_model="claude-judge",
            settings={"max_tool_steps": 5, "max_tokens": 1024, "mcp": {}, "ignore_tools": [], "prices": prices},
            tools_offered=[],
        )
        return asyncio.run(eval_loop(agent, definitions, _GRADERS, {"claude-judge": judge}, "run_1", recorder, con))
    finally:
        con.close()


def test_a_run_records_every_call_and_derives_its_results(tmp_path: Path):
    path = str(tmp_path / "results.duckdb")
    agent = _ScriptedAgent(
        [
            model_call(claude_reply(tool_use("t1", "query_warehouse", {"sql": SQL}))),
            tool_call("t1", "query_warehouse", {"sql": SQL}, {"content": [text("2297")], "isError": False}),
            model_call(claude_reply(text("There were 2,297 orders."))),
        ]
    )
    evals = [definition(grading_method="extract_match", expected_answer="2297", expected_sources=["orders"])]

    (row,) = _run_loop(path, agent, _ScriptedJudge('{"extracted_answer": "2297"}'), evals)

    assert (row["accuracy_score"], row["provenance_score"], row["extracted_answer"]) == (1.0, 1.0, "2297")
    assert [r["accuracy_score"] for r in read_all_results(path)] == [1.0]  # written as the eval ended
    (rec,) = read_records(path)
    assert [e["kind"] for e in rec["events"]] == ["model_call", "tool_call", "model_call", "grading_call"]
    grading_request = json.loads(rec["events"][3]["request"])
    assert "There were 2,297 orders." in grading_request["prompt"]
    assert grading_request["schema"]["required"] == ["extracted_answer"]
    assert "effort" not in grading_request  # none set: the provider's default


def test_the_grading_effort_is_sent_recorded_and_stored(tmp_path: Path):
    path = str(tmp_path / "results.duckdb")
    agent = _ScriptedAgent([model_call(claude_reply(text("2297")))])
    judge = _ScriptedJudge('{"score": 1.0, "rationale": "right"}')
    con = connect(path)
    try:
        recorder = RunRecorder(con)
        recorder.start_run(
            "run_1",
            agent_name="demo",
            target="demo",
            model="claude-test",
            judge_model="claude-judge",
            settings={"max_tool_steps": 5, "mcp": {}, "ignore_tools": [], "effort": "high", "grading_effort": "low"},
            tools_offered=[],
        )
        evals = [definition(grading_method="llm_judge", expected_answer="2297")]
        graders = dict.fromkeys(_GRADERS, ModelRef("claude-judge", "low"))
        (row,) = asyncio.run(eval_loop(agent, evals, graders, {"claude-judge": judge}, "run_1", recorder, con))
    finally:
        con.close()

    assert judge.efforts == ["low"]
    assert (row["effort"], row["grading_effort"]) == ("high", "low")
    (rec,) = read_records(path)
    assert json.loads(rec["events"][1]["request"])["effort"] == "low"
    (stored,) = read_all_results(path)
    assert (stored["effort"], stored["grading_effort"]) == ("high", "low")


def test_each_result_stores_its_estimated_cost_at_the_prices_the_run_saved(tmp_path: Path):
    path = str(tmp_path / "results.duckdb")
    agent = _ScriptedAgent([model_call(claude_reply(text("2297")))])
    evals = [definition(grading_method="llm_judge", expected_answer="2297")]
    # claude_reply reports 10 input and 5 output tokens; the judge's reply the same.
    prices = {"models": {"claude-test": {"input": 1.0, "output": 2.0, "cache_read": 0.1, "cache_write": 1.25}}}

    (row,) = _run_loop(path, agent, _ScriptedJudge('{"score": 1.0}'), evals, prices=prices)

    assert row["agent_cost_usd"] == pytest.approx((10 * 1.0 + 5 * 2.0) / 1e6)
    assert row["grading_cost_usd"] is None  # claude-judge has no saved price: unknown, not 0
    (stored,) = read_all_results(path)
    assert stored["agent_cost_usd"] == pytest.approx(row["agent_cost_usd"])


def test_a_run_prints_each_eval_as_it_finishes_without_its_prompt(tmp_path: Path, capsys):
    agent = _ScriptedAgent([model_call(claude_reply(text("2297")))])
    evals = [definition(grading_method="llm_judge", expected_answer="2297")]

    _run_loop(str(tmp_path / "results.duckdb"), agent, _ScriptedJudge("not json"), evals)

    out = capsys.readouterr().out
    assert out.startswith(f"[1/1] {evals[0].eval_id} ... FAIL  accuracy 0.00 · provenance —")
    assert f"    WARNING: {evals[0].eval_id}: {UNREADABLE_REPLY}" in out
    assert evals[0].prompt not in out


def test_an_unreadable_grading_reply_fails_only_that_eval(tmp_path: Path):
    path = str(tmp_path / "results.duckdb")
    agent = _ScriptedAgent([model_call(claude_reply(text("2297")))])
    evals = [definition(grading_method="llm_judge", expected_answer="2297")]

    rows = _run_loop(path, agent, _ScriptedJudge("not json"), evals)

    assert [r["accuracy_score"] for r in rows] == [0.0]
    assert rows[0]["accuracy_rationale"].startswith(UNREADABLE_REPLY)
    (rec,) = read_records(path)
    assert [e["kind"] for e in rec["events"]] == ["model_call", "grading_call"]


def test_a_tool_call_stopped_by_the_timeout_is_named_under_the_eval(tmp_path: Path, capsys):
    sql = {"sql": "select count(*) from orders"}
    stopped = mcp_result(f"{TIMED_OUT} 120s (tool_timeout).", is_error=True)
    agent = _ScriptedAgent(
        [
            model_call(claude_reply(tool_use("t1", "query_warehouse", sql))),
            tool_call("t1", "query_warehouse", sql, stopped),
            model_call(claude_reply(text("I couldn't get the data."))),
        ]
    )
    evals = [definition(expected_answer="2297")]

    (row,) = _run_loop(str(tmp_path / "results.duckdb"), agent, _ScriptedJudge("unused"), evals)

    # The agent answered, so it's graded like any wrong answer; the warning says why.
    assert row["status"] == "graded" and row["accuracy_score"] == 0.0
    out = capsys.readouterr().out
    assert f"    WARNING: {evals[0].eval_id}: 1 tool call was stopped after 120s (tool_timeout)." in out


class _FailingJudge:
    async def complete(self, prompt, model, max_tokens, schema, effort=None):
        raise RuntimeError("the grading API is down")


def test_an_eval_whose_grading_fails_is_stored_as_an_error(tmp_path: Path, capsys):
    path = str(tmp_path / "results.duckdb")
    agent = _ScriptedAgent([model_call(claude_reply(text("2297")))])
    evals = [definition(grading_method="llm_judge", expected_answer="2297")]

    (row,) = _run_loop(path, agent, _FailingJudge(), evals)

    (rec,) = read_records(path)
    assert [e["kind"] for e in rec["events"]] == ["model_call", "grading_call", "eval_error"]
    assert rec["events"][-1]["error"] == "RuntimeError: the grading API is down"
    (stored,) = read_all_results(path)
    assert stored["status"] == row["status"] == "error"
    assert stored["accuracy_score"] is None and stored["provenance_score"] is None
    assert stored["accuracy_rationale"] == f"{EVAL_ERROR}RuntimeError: the grading API is down"
    # The agent finished, so its answer and the cost of its calls are kept.
    assert stored["agent_answer"] == "2297"
    assert stored["agent_input_tokens"] == 10
    assert "ERROR  RuntimeError: the grading API is down" in capsys.readouterr().out


class _AgentFailingOn:
    """Answers every eval with `2297`, except the one whose prompt is `fail`: there it
    queries once, then its next model call raises, as a provider outage would."""

    async def run(self, prompt, record):
        calls = [model_call(claude_reply(text("2297")))]
        if prompt == "fail":
            calls = [
                model_call(claude_reply(tool_use("t1", "query_warehouse", {"sql": "select 1 from orders"}))),
                tool_call("t1", "query_warehouse", {"sql": "select 1 from orders"}, mcp_result("1")),
            ]
        for kind, provider, request, response in calls:
            await record.call(kind, provider, request, _returns(response))
        if prompt == "fail":
            await record.call("model_call", "anthropic", {"model": "claude-test"}, _raises(RuntimeError("overloaded")))


async def _raises(exc):
    raise exc


def test_an_eval_that_errors_doesnt_stop_the_run(tmp_path: Path):
    path = str(tmp_path / "results.duckdb")
    evals = [
        definition(eval_id="q1", prompt="p", expected_answer="2297"),
        definition(eval_id="q2", prompt="fail", expected_answer="2297", expected_sources=["orders"]),
        definition(eval_id="q3", prompt="p", expected_answer="2297"),
    ]

    rows = _run_loop(path, _AgentFailingOn(), _ScriptedJudge("unused"), evals)

    assert [r["status"] for r in rows] == ["graded", "error", "graded"]
    assert [r["accuracy_score"] for r in rows] == [1.0, None, 1.0]
    assert len(read_records(path)) == 3
    errored = rows[1]
    assert errored["agent_answer"] is None and not errored["hit_step_limit"]
    assert errored["steps"] == 1  # the call that failed isn't a step
    # What it read before the error is still recorded, without a provenance score.
    assert errored["provenance_score"] is None and errored["provenance_min_score"] is None
    assert [s["name"] for s in errored["queried_sources"]] == ["orders"]


def test_the_run_summary_lists_errors_before_evals_below_threshold(tmp_path: Path):
    path = str(tmp_path / "results.duckdb")
    evals = [
        definition(eval_id="q1", prompt="p", expected_answer="2297"),
        definition(eval_id="q2", prompt="fail"),
        definition(eval_id="q3", prompt="p", expected_answer="wrong"),
    ]
    rows = _run_loop(path, _AgentFailingOn(), _ScriptedJudge("unused"), evals)

    assert failure_summary(rows, failing_rows(rows)) == [
        "1/3 eval(s) stopped with an error this run:",
        "  - q2: RuntimeError: overloaded",
        "1/3 eval(s) below threshold this run:",
        "  - q3: accuracy 0.00 < 0.8",
    ]


def test_rebuild_keeps_errored_evals(tmp_path: Path):
    path = str(tmp_path / "results.duckdb")
    _run_loop(path, _AgentFailingOn(), _ScriptedJudge("unused"), [definition(prompt="fail")])

    result = CliRunner().invoke(main, ["rebuild", "--results-path", path])

    assert result.exit_code == 0, result.output
    assert "Rebuilt 1 result(s)" in result.output
    assert read_all_results(path)[0]["status"] == "error"


_LS_EVALS = """
evals:
  - category: sales
    tags: [smoke]
    tests:
      - {id: revenue_1997, prompt: p, expected_answer: "1"}
      - {title: Average order total, prompt: p, expected_answer: "2", tags: [smoke, slow]}
  - category: customers
    tests:
      - {id: top_segment, prompt: p, expected_answer: BUILDING}
"""


def test_ls_lists_ids_categories_and_tags(tmp_path: Path):
    (tmp_path / "evals.yml").write_text(_LS_EVALS)

    result = CliRunner().invoke(main, ["ls", "--evals-dir", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        "revenue_1997         sales      smoke",
        "average_order_total  sales      smoke, slow",  # the id made from the title
        "top_segment          customers",
    ]


def test_ls_takes_the_same_selectors_as_run(tmp_path: Path):
    (tmp_path / "evals.yml").write_text(_LS_EVALS)

    result = CliRunner().invoke(
        main, ["ls", "--evals-dir", str(tmp_path), "--select", "tag:smoke top_segment", "--exclude", "tag:slow"]
    )

    assert [line.split()[0] for line in result.output.splitlines()] == ["revenue_1997", "top_segment"]


def test_ls_names_a_selector_that_matches_nothing(tmp_path: Path):
    (tmp_path / "evals.yml").write_text(_LS_EVALS)

    result = CliRunner().invoke(main, ["ls", "--evals-dir", str(tmp_path), "--select", "revenue_1996"])

    assert result.exit_code != 0
    assert "No eval has id 'revenue_1996'" in result.output


def test_a_grading_model_from_a_lower_tier_gets_a_warning(fake_run, in_tmp_dir):
    _run_capturing_models(fake_run, ["--model", "claude-opus-5-5", "--grading-model", "claude-haiku-5-5"])

    assert (
        "WARNING: The grading model claude-haiku-5-5 looks less capable than the agent's claude-opus-5-5."
        in (fake_run["output"])
    )
    assert "#choosing-the-grading-model" in fake_run["output"]


def test_tiers_compare_within_a_provider_only():
    from honest_agent.models import looks_less_capable

    assert looks_less_capable("claude-sonnet-5-5", "claude-opus-5-5")
    assert looks_less_capable("gpt-6-luna", "gpt-6-astra")
    assert not looks_less_capable("claude-opus-5-5", "claude-haiku-5-5")
    assert not looks_less_capable("claude-sonnet-5-5", "claude-sonnet-5")  # same tier
    assert not looks_less_capable("claude-haiku-5-5", "gpt-6-astra")  # two providers
    assert not looks_less_capable("gpt-5.5", "gpt-6-astra")  # no tier in the name
