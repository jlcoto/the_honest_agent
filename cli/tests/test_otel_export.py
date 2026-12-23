"""Covers `honest-agent export --otlp` (otel_export.py): raw records built through the real
recorder (tests/recorded.py) are derived with `rebuild`, then exported to an in-memory
exporter in place of OTLP."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import pytest
from click.testing import CliRunner
from opentelemetry.sdk.trace.export import SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from recorded import claude_reply, definition, grading_call, mcp_result, model_call, record, text, tool_call, tool_use

from honest_agent import otel_export
from honest_agent.cli import main
from honest_agent.raw import read_records
from honest_agent.sql_guard import TIMED_OUT, refusal
from honest_agent.storage import read_all_results

SQL = "select count(*) from orders"


@pytest.fixture
def exporter(monkeypatch) -> InMemorySpanExporter:
    """Stands in for the OTLP exporter the command builds; keeps what it was sent."""
    memory = InMemorySpanExporter()
    memory.shutdown = lambda: None  # the command shuts it down; keep the spans readable
    monkeypatch.setattr(
        "opentelemetry.exporter.otlp.proto.http.trace_exporter.OTLPSpanExporter", lambda *a, **k: memory
    )
    for name in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_SERVICE_NAME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv(otel_export.CAPTURE_CONTENT_ENV, raising=False)
    return memory


def _agent_events(sql: str = SQL, answer: str = "4") -> list[tuple]:
    return [
        model_call(claude_reply(tool_use("t1", "query_warehouse", {"sql": sql}))),
        tool_call("t1", "query_warehouse", {"sql": sql}, mcp_result(answer)),
        model_call(claude_reply(text(answer))),
    ]


def _derive(path: str) -> None:
    """Writes the evals' `results` rows, as `run` does when each eval ends."""
    assert CliRunner().invoke(main, ["rebuild", "--results-path", path]).exit_code == 0


def _recorded(tmp_path: Path, **overrides) -> str:
    """Two evals of one run, derived: q1 answers right, q2 wrong."""
    path = str(tmp_path / "results.duckdb")
    record(path, _agent_events(), **overrides)
    record(path, _agent_events(answer="5"), result_id="r2", eval_definition=definition(eval_id="q2"), **overrides)
    _derive(path)
    return path


def _export(path: str, *args: str):
    return CliRunner().invoke(main, ["export", "--otlp", "--results-path", path, *args])


def _by_name(spans) -> dict:
    return {span.name: span for span in spans}


def test_export_sends_one_trace_per_eval_with_a_span_per_call(tmp_path: Path, exporter):
    path = _recorded(tmp_path)

    result = _export(path)

    assert result.exit_code == 0, result.output
    assert "Sent 2 eval(s) from 1 run(s)" in result.output
    assert "2 trace(s), 8 spans" in result.output
    spans = exporter.get_finished_spans()
    roots = [span for span in spans if span.parent is None]
    assert sorted(span.attributes["honest_agent.eval_id"] for span in roots) == ["q1", "q2"]
    for root in roots:
        children = [span for span in spans if span.parent is not None and span.parent.span_id == root.context.span_id]
        assert [span.name for span in children] == [
            "chat claude-test",
            "execute_tool query_warehouse",
            "chat claude-test",
        ]
        assert all(span.context.trace_id == root.context.trace_id for span in children)
        assert root.name == "invoke_agent demo"
        assert root.attributes["gen_ai.operation.name"] == "invoke_agent"
        assert root.attributes["session.id"] == "run_1"


def test_export_ids_are_the_same_every_time(tmp_path: Path, exporter):
    path = _recorded(tmp_path)

    _export(path)
    first = sorted((s.context.trace_id, s.context.span_id) for s in exporter.get_finished_spans())
    exporter.clear()
    _export(path, "--force")
    second = sorted((s.context.trace_id, s.context.span_id) for s in exporter.get_finished_spans())

    assert first == second
    assert otel_export.trace_id("r1") in {trace for trace, _ in first}


def test_export_keeps_the_recorded_times(tmp_path: Path, exporter):
    path = _recorded(tmp_path)

    _export(path)

    (record_r1, *_) = read_records(path, run_id="run_1")
    root = next(
        s for s in exporter.get_finished_spans() if s.parent is None and s.attributes["honest_agent.result_id"] == "r1"
    )
    started = record_r1["eval"]["started_at"].replace(tzinfo=UTC)
    assert datetime.fromtimestamp(root.start_time / 1e9, UTC) == started
    assert root.end_time >= max(
        s.end_time for s in exporter.get_finished_spans() if s.context.trace_id == root.context.trace_id
    )


def test_export_records_tokens_on_each_model_call(tmp_path: Path, exporter):
    _export(_recorded(tmp_path))

    chat = next(s for s in exporter.get_finished_spans() if s.name.startswith("chat"))
    assert chat.attributes["gen_ai.provider.name"] == "anthropic"
    assert chat.attributes["gen_ai.request.model"] == "claude-test"
    assert (chat.attributes["gen_ai.usage.input_tokens"], chat.attributes["gen_ai.usage.output_tokens"]) == (10, 5)
    assert list(chat.attributes["gen_ai.response.finish_reasons"]) == ["tool_use"]
    assert "gen_ai.usage.cache_read.input_tokens" not in chat.attributes  # no caching: left out


def test_export_records_cache_tokens(tmp_path: Path, exporter):
    path = str(tmp_path / "results.duckdb")
    reply = claude_reply(text("4"))
    reply["usage"] |= {"cache_read_input_tokens": 30, "cache_creation_input_tokens": 20}
    record(path, [model_call(reply)])
    _derive(path)

    _export(path)

    chat = next(s for s in exporter.get_finished_spans() if s.name.startswith("chat"))
    assert chat.attributes["gen_ai.usage.cache_read.input_tokens"] == 30
    assert chat.attributes["gen_ai.usage.cache_write.input_tokens"] == 20


def test_export_puts_the_verdicts_on_the_eval_span(tmp_path: Path, exporter):
    _export(_recorded(tmp_path))

    roots = {s.attributes["honest_agent.eval_id"]: s for s in exporter.get_finished_spans() if s.parent is None}
    (right,) = roots["q1"].events
    (wrong,) = roots["q2"].events  # no expected sources: provenance isn't checked, so no verdict
    assert right.name == "gen_ai.evaluation.result"
    assert right.attributes["gen_ai.evaluation.name"] == "accuracy"
    assert (right.attributes["gen_ai.evaluation.score.value"], right.attributes["gen_ai.evaluation.score.label"]) == (
        1.0,
        "pass",
    )
    assert (wrong.attributes["gen_ai.evaluation.score.value"], wrong.attributes["gen_ai.evaluation.score.label"]) == (
        0.0,
        "fail",
    )


def test_export_leaves_content_out_unless_asked(tmp_path: Path, exporter, monkeypatch):
    path = _recorded(tmp_path)

    result = _export(path)

    assert f"set {otel_export.CAPTURE_CONTENT_ENV}=true" in result.output
    sent = json.dumps([dict(s.attributes) for s in exporter.get_finished_spans()])
    sent += json.dumps([dict(e.attributes) for s in exporter.get_finished_spans() for e in s.events])
    assert SQL not in sent
    assert "What is 2+2?" not in sent
    assert "gen_ai.input.messages" not in sent
    assert "gen_ai.evaluation.explanation" not in sent

    exporter.clear()
    monkeypatch.setenv(otel_export.CAPTURE_CONTENT_ENV, "true")
    _export(path, "--force")

    spans = exporter.get_finished_spans()
    tool = next(s for s in spans if s.name.startswith("execute_tool"))
    assert json.loads(tool.attributes["gen_ai.tool.call.arguments"]) == {"sql": SQL}
    assert tool.attributes["gen_ai.tool.call.result"] == "4"
    root = next(s for s in spans if s.parent is None and s.attributes["honest_agent.eval_id"] == "q1")
    assert json.loads(root.attributes["gen_ai.input.messages"]) == [
        {"role": "user", "parts": [{"type": "text", "content": "What is 2+2?"}]}
    ]
    assert json.loads(root.attributes["gen_ai.output.messages"]) == [
        {"role": "assistant", "parts": [{"type": "text", "content": "4"}]}
    ]
    first_call, *_ = sorted((s for s in spans if s.name.startswith("chat")), key=lambda s: s.start_time)
    assert json.loads(first_call.attributes["gen_ai.output.messages"]) == [
        {"role": "assistant", "parts": [{"type": "text", "content": ""}], "finish_reason": "tool_use"}
    ]


def test_export_marks_tool_calls_the_sql_guard_refused(tmp_path: Path, exporter):
    path = str(tmp_path / "results.duckdb")
    delete = "delete from orders"
    record(
        path,
        [
            model_call(claude_reply(tool_use("t1", "query_warehouse", {"sql": delete}))),
            tool_call("t1", "query_warehouse", {"sql": delete}, mcp_result(refusal(delete), is_error=True)),
            model_call(claude_reply(text("4"))),
        ],
    )
    _derive(path)

    _export(path)

    tool = next(s for s in exporter.get_finished_spans() if s.name.startswith("execute_tool"))
    assert tool.attributes["honest_agent.tool.refused"] is True
    assert tool.status.status_code == StatusCode.ERROR
    assert tool.status.description is None  # the refusal quotes the SQL: content


def test_export_marks_an_eval_that_stopped_with_an_error(tmp_path: Path, exporter):
    path = str(tmp_path / "results.duckdb")
    record(path, [model_call(claude_reply(text("4"))), grading_call("not json")])
    # An eval_error row, the way `run` records an eval it had to stop.
    con = duckdb.connect(path)
    con.execute(
        "insert into raw.events values "
        "('e9', 'r1', 2, 'eval_error', null, now()::timestamp, 0, null, null, 'judge failed')"
    )
    con.close()
    assert CliRunner().invoke(main, ["rebuild", "--results-path", path]).exit_code == 0

    _export(path)

    root = next(s for s in exporter.get_finished_spans() if s.parent is None)
    assert root.status.status_code == StatusCode.ERROR
    assert root.attributes["error.type"] == "eval_error"
    assert root.events == ()
    assert read_all_results(path)[0]["status"] == "error"


def test_the_first_export_starts_from_the_latest_run(tmp_path: Path, exporter):
    path = str(tmp_path / "results.duckdb")
    record(path, _agent_events())
    record(path, _agent_events(), run_id="run_2", result_id="r2")
    _derive(path)

    result = _export(path)

    assert "First export of demo" in result.output
    assert "Earlier runs stay out" in result.output
    assert {s.attributes["session.id"] for s in exporter.get_finished_spans() if s.parent is None} == {"run_2"}


def test_export_needs_a_destination(tmp_path: Path, exporter):
    result = CliRunner().invoke(main, ["export", "--results-path", str(tmp_path / "results.duckdb")])

    assert result.exit_code == 2
    assert "--otlp" in result.output


def test_export_says_when_there_is_nothing_to_send(tmp_path: Path, exporter):
    path = str(tmp_path / "results.duckdb")

    assert "No results file at" in _export(path).output
    record(path, _agent_events())
    result = _export(path, "--run-id", "nope")
    assert result.exit_code == 1
    assert "No raw records for run nope" in result.output


def test_export_fails_when_the_backend_refuses(tmp_path: Path, exporter):
    exporter.export = lambda spans: SpanExportResult.FAILURE

    result = _export(_recorded(tmp_path))

    assert result.exit_code == 1
    assert "didn't accept the spans" in result.output


def _started(path: str, run_id: str, when: str) -> None:
    """Sets when a run (and its evals) started, as if it ran then."""
    con = duckdb.connect(path)
    con.execute("update raw.runs set started_at = ?::timestamp where run_id = ?", [when, run_id])
    con.execute("update raw.evals set started_at = ?::timestamp where run_id = ?", [when, run_id])
    con.close()


def _run(path: str, run_id: str, when: str, agent_name: str = "demo") -> None:
    record(path, _agent_events(), run_id=run_id, result_id=f"r_{run_id}", agent_name=agent_name)
    _started(path, run_id, when)
    _derive(path)


def _sent_runs(exporter: InMemorySpanExporter) -> set[str]:
    runs = {s.attributes["session.id"] for s in exporter.get_finished_spans() if s.parent is None}
    exporter.clear()
    return runs


def test_each_eval_is_sent_once(tmp_path: Path, exporter):
    path = str(tmp_path / "results.duckdb")
    _run(path, "day_1", "2026-12-01 08:00")
    assert _sent_runs(exporter) == set() and _export(path).exit_code == 0
    assert _sent_runs(exporter) == {"day_1"}

    result = _export(path)

    assert "Nothing new to export" in result.output
    assert _sent_runs(exporter) == set()
    _run(path, "day_2", "2026-12-02 08:00")
    _export(path)
    assert _sent_runs(exporter) == {"day_2"}


def test_a_missed_day_is_caught_up(tmp_path: Path, exporter):
    path = str(tmp_path / "results.duckdb")
    _run(path, "day_1", "2026-12-01 08:00")
    _export(path)
    _sent_runs(exporter)
    _run(path, "day_2", "2026-12-02 08:00")
    sending = exporter.export
    exporter.export = lambda spans: SpanExportResult.FAILURE
    assert _export(path).exit_code == 1  # the backend was down
    exporter.export = sending
    _run(path, "day_3", "2026-12-03 08:00")

    _export(path)

    assert _sent_runs(exporter) == {"day_2", "day_3"}


def test_a_failed_request_keeps_the_evals_sent_before_it(tmp_path: Path, exporter, monkeypatch):
    path = str(tmp_path / "results.duckdb")
    _run(path, "day_1", "2026-12-01 08:00")
    record(path, _agent_events(), run_id="day_1", result_id="r_second")
    _derive(path)
    monkeypatch.setattr(otel_export, "_BATCH", 4)  # one eval (4 spans) per request
    calls = []
    sending = exporter.export

    def second_fails(spans):
        calls.append(len(spans))
        return sending(spans) if len(calls) == 1 else SpanExportResult.FAILURE

    exporter.export = second_fails
    result = _export(path)

    assert calls == [4, 4]
    assert "1 of 2 evals were sent; the next export tries the rest again" in result.output
    exporter.export = sending
    exporter.clear()
    _export(path)
    (root,) = [s for s in exporter.get_finished_spans() if s.parent is None]
    assert root.attributes["honest_agent.result_id"] == "r_second"


def test_the_first_export_starts_each_agent_from_its_latest_run(tmp_path: Path, exporter):
    path = str(tmp_path / "results.duckdb")
    _run(path, "sales_old", "2026-12-01 08:00", agent_name="sales")
    _run(path, "sales_new", "2026-12-02 08:00", agent_name="sales")
    _run(path, "finance_new", "2026-12-02 07:00", agent_name="finance")

    result = _export(path)

    assert _sent_runs(exporter) == {"sales_new", "finance_new"}
    assert "First export of finance" in result.output and "First export of sales" in result.output


def test_since_sends_older_runs_and_moves_the_starting_point(tmp_path: Path, exporter):
    path = str(tmp_path / "results.duckdb")
    _run(path, "oct", "2026-10-05 08:00")
    _run(path, "nov", "2026-11-05 08:00")
    _run(path, "dec", "2026-12-05 08:00")
    _export(path)
    assert _sent_runs(exporter) == {"dec"}

    _export(path, "--since", "2026-11-01")

    assert _sent_runs(exporter) == {"nov"}
    _run(path, "dec_2", "2026-12-06 08:00")
    _export(path)
    assert _sent_runs(exporter) == {"dec_2"}  # October stays out


def test_a_later_since_skips_a_gap_for_good(tmp_path: Path, exporter):
    path = str(tmp_path / "results.duckdb")
    _run(path, "day_1", "2026-12-01 08:00")
    _export(path)
    _sent_runs(exporter)
    _run(path, "day_2", "2026-12-02 08:00")
    _run(path, "day_3", "2026-12-03 08:00")

    _export(path, "--since", "2026-12-03")
    assert _sent_runs(exporter) == {"day_3"}
    _export(path)

    assert _sent_runs(exporter) == set()


def test_run_id_sends_one_run_without_moving_the_starting_point(tmp_path: Path, exporter):
    path = str(tmp_path / "results.duckdb")
    _run(path, "oct", "2026-10-05 08:00")
    _run(path, "nov", "2026-11-05 08:00")
    _run(path, "dec", "2026-12-05 08:00")
    _export(path)
    _sent_runs(exporter)

    _export(path, "--run-id", "oct")
    assert _sent_runs(exporter) == {"oct"}
    _run(path, "dec_2", "2026-12-06 08:00")
    _export(path)

    assert _sent_runs(exporter) == {"dec_2"}  # not November


def test_run_id_refuses_a_run_the_endpoint_has_unless_forced(tmp_path: Path, exporter):
    path = str(tmp_path / "results.duckdb")
    _run(path, "dec", "2026-12-05 08:00")
    _export(path)
    _sent_runs(exporter)

    result = _export(path, "--run-id", "dec")

    assert result.exit_code == 1
    assert "already has run dec" in result.output and "--force" in result.output
    result = _export(path, "--run-id", "dec", "--force")
    assert _sent_runs(exporter) == {"dec"}
    assert "1 of them were there already and went again" in result.output


def test_each_endpoint_keeps_its_own_record(tmp_path: Path, exporter, monkeypatch):
    path = str(tmp_path / "results.duckdb")
    _run(path, "dec", "2026-12-05 08:00")
    _export(path)
    _sent_runs(exporter)

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://cloud.langfuse.com/api/public/otel")
    result = _export(path)

    assert "to https://cloud.langfuse.com/api/public/otel/v1/traces" in result.output
    assert _sent_runs(exporter) == {"dec"}


def test_since_and_run_id_do_not_go_together(tmp_path: Path, exporter):
    path = str(tmp_path / "results.duckdb")
    _run(path, "dec", "2026-12-05 08:00")

    result = _export(path, "--since", "2026-12-01", "--run-id", "dec")

    assert result.exit_code == 2


def test_rebuild_keeps_the_export_record(tmp_path: Path, exporter):
    path = str(tmp_path / "results.duckdb")
    _run(path, "dec", "2026-12-05 08:00")
    _export(path)
    _sent_runs(exporter)

    assert CliRunner().invoke(main, ["rebuild", "--results-path", path]).exit_code == 0
    _export(path)

    assert _sent_runs(exporter) == set()


def _insert_event(path: str, result_id: str, seq: int, kind: str, provider, request, response, error) -> None:
    """Adds a raw event by hand, for shapes the recorder helpers don't build."""
    con = duckdb.connect(path)
    con.execute(
        "insert into raw.events values (?, ?, ?, ?, ?, now()::timestamp, 0, ?, ?, ?)",
        [
            f"e_{result_id}_{seq}",
            result_id,
            seq,
            kind,
            provider,
            json.dumps(request) if request is not None else None,
            json.dumps(response) if response is not None else None,
            error,
        ],
    )
    con.close()


def test_an_error_text_stays_out_without_the_content_switch(tmp_path: Path, exporter):
    from pydantic import BaseModel, ValidationError

    class Query(BaseModel):
        sql: int

    try:
        Query(sql="select email from customers")
    except ValidationError as exc:
        error = repr(exc)
    path = str(tmp_path / "results.duckdb")
    record(path, [model_call(claude_reply(text("4")))])
    _insert_event(path, "r1", 1, "model_call", "anthropic", {"model": "claude-test", "messages": []}, None, error)
    _insert_event(
        path,
        "r1",
        2,
        "tool_call",
        "mcp",
        {"tool_use_id": "t9", "name": "query_warehouse", "arguments": {}},
        None,
        "TimeoutError('slow')",
    )
    _derive(path)

    _export(path)

    spans = exporter.get_finished_spans()
    failed_call = next(s for s in spans if s.attributes.get("honest_agent.seq") == 1)
    assert failed_call.attributes["error.type"] == "_OTHER"
    assert failed_call.status.description is None
    assert "customers" not in json.dumps([dict(s.attributes) for s in spans])
    timed_out = next(s for s in spans if s.attributes.get("honest_agent.seq") == 2)
    assert timed_out.attributes["error.type"] == "TimeoutError"


def test_a_decision_models_answers_are_its_output(tmp_path: Path, exporter, monkeypatch):
    path = str(tmp_path / "results.duckdb")
    answers = [{"name": "correct", "probability": 0.92}]
    record(
        path,
        [
            model_call(claude_reply(text("4"))),
            (
                "grading_call",
                "openai_decisions",
                {"model": "decision:test", "input": "The answer was 4.", "question": "Is it 4?"},
                {"answers": answers, "usage": {"input_tokens": 7, "output_tokens": 1}},
            ),
        ],
    )
    _derive(path)
    monkeypatch.setenv(otel_export.CAPTURE_CONTENT_ENV, "true")

    _export(path)

    grading = next(
        s for s in exporter.get_finished_spans() if s.attributes.get("honest_agent.call_kind") == "grading_call"
    )
    assert grading.attributes["gen_ai.provider.name"] == "openai"
    (output,) = json.loads(grading.attributes["gen_ai.output.messages"])
    assert json.loads(output["parts"][0]["content"]) == answers
    assert json.loads(grading.attributes["gen_ai.input.messages"]) == [
        {"role": "user", "parts": [{"type": "text", "content": "The answer was 4."}]}
    ]


def test_an_eval_without_a_result_waits(tmp_path: Path, exporter):
    path = _recorded(tmp_path)
    record(path, _agent_events(), result_id="r_killed", eval_definition=definition(eval_id="q3"))

    result = _export(path)

    assert "Sent 2 eval(s)" in result.output
    assert "Left out 1 eval(s) that have no result yet" in result.output
    assert "r_killed" not in {
        s.attributes["honest_agent.result_id"] for s in exporter.get_finished_spans() if s.parent is None
    }
    exporter.clear()
    _derive(path)
    _export(path)
    (root,) = [s for s in exporter.get_finished_spans() if s.parent is None]
    assert root.attributes["honest_agent.result_id"] == "r_killed"


def test_runs_without_an_agent_name_are_exported_once(tmp_path: Path, exporter):
    path = _recorded(tmp_path)
    con = duckdb.connect(path)
    con.execute("update raw.runs set agent_name = null")
    con.close()

    result = _export(path)

    assert "First export of runs without an agent name" in result.output
    root = next(s for s in exporter.get_finished_spans() if s.parent is None)
    assert root.name == "invoke_agent"
    assert "gen_ai.agent.name" not in root.attributes
    assert "Nothing new to export" in _export(path).output


def test_export_marks_a_tool_call_that_timed_out(tmp_path: Path, exporter):
    path = str(tmp_path / "results.duckdb")
    stopped = f"{TIMED_OUT} 30 seconds."
    record(
        path,
        [
            model_call(claude_reply(tool_use("t1", "query_warehouse", {"sql": SQL}))),
            tool_call("t1", "query_warehouse", {"sql": SQL}, mcp_result(stopped, is_error=True)),
            model_call(claude_reply(text("4"))),
        ],
    )
    _derive(path)

    _export(path)

    tool = next(s for s in exporter.get_finished_spans() if s.name.startswith("execute_tool"))
    assert tool.attributes["honest_agent.tool.timed_out"] is True
    assert tool.attributes["gen_ai.tool.type"] == "function"
    assert tool.attributes["gen_ai.tool.call.id"] == "t1"


def test_requests_never_split_an_eval(monkeypatch):
    monkeypatch.setattr(otel_export, "_BATCH", 4)
    evals = [({"id": size}, [None] * size) for size in (2, 6, 1, 3)]

    groups = otel_export.batches(evals)

    assert [[record["id"] for record, _ in group] for group in groups] == [[2], [6], [1, 3]]


def test_the_same_endpoint_written_another_way_is_the_same(tmp_path: Path, exporter, monkeypatch):
    path = _recorded(tmp_path)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://cloud.langfuse.com/api/public/otel")
    _export(path)

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "HTTPS://Cloud.Langfuse.com/api/public/otel/")
    result = _export(path)

    assert "Nothing new to export to https://cloud.langfuse.com/api/public/otel/v1/traces" in result.output


def test_an_eval_the_backend_refuses_does_not_hold_back_the_others(tmp_path: Path, exporter):
    path = _recorded(tmp_path)
    sending = exporter.export

    def refuses_r2(spans):
        if any(s.attributes.get("honest_agent.result_id") == "r2" for s in spans):
            return SpanExportResult.FAILURE
        return sending(spans)

    exporter.export = refuses_r2
    result = _export(path)

    assert result.exit_code == 1
    assert "1 of 2 evals were sent" in result.output
    assert "It refused these evals even alone: q2 (run run_1)" in result.output
    assert _sent_runs(exporter) == {"run_1"}
    exporter.export = sending
    _export(path)
    (root,) = [s for s in exporter.get_finished_spans() if s.parent is None]
    assert root.attributes["honest_agent.result_id"] == "r2"


def test_export_stops_when_the_backend_keeps_refusing(tmp_path: Path, exporter, monkeypatch):
    path = str(tmp_path / "results.duckdb")
    for n in range(6):
        record(path, _agent_events(), result_id=f"r{n}", eval_definition=definition(eval_id=f"q{n}"))
    _derive(path)
    monkeypatch.setattr(otel_export, "_BATCH", 8)  # two evals per request
    calls = []

    def refuses(spans):
        calls.append(len(spans))
        return SpanExportResult.FAILURE

    exporter.export = refuses
    result = _export(path)

    assert calls == [8, 4, 4]  # the first request, then its evals alone, then it stops
    assert "Check OTEL_EXPORTER_OTLP_ENDPOINT" in result.output
