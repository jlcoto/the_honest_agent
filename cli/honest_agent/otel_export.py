"""Rebuilds finished runs from the raw layer (raw.py) as OpenTelemetry spans and sends
them over OTLP, for `honest-agent export --otlp`. The run loop doesn't change: like
`rebuild`, this reads what a run recorded, after the fact.

One trace per eval (`invoke_agent`), with a `chat` span per model or grading call and an
`execute_tool` span per tool call, named and attributed per the OpenTelemetry GenAI
semantic conventions. The verdicts go on the eval's span as `gen_ai.evaluation.result`
events. `session.id` is the run id, so a backend that groups by session (Langfuse) shows
a run's evals together.

Spans keep the times the run recorded, and their IDs are hashes of the run's own
random ids (`result_id`, plus the call's `seq`): an eval always gets the same IDs.

The command remembers what each endpoint has (`otel_exports`) and from which run on it
exports each agent (`otel_export_starts`), so a daily export sends only what's new:
backends like Langfuse keep both copies of a span sent twice and count it twice. An eval
goes twice only when a request reached the endpoint but its answer didn't come back.

Content (prompts, answers, SQL, tool results, the judge's rationale) is only sent with
OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=true, the standard switch: the raw
layer keeps everything, and the export decides what leaves.

Needs the `otel` extra (opentelemetry-sdk and the OTLP/HTTP exporter); the backend and
its auth come from the standard OTEL_EXPORTER_OTLP_* variables.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple
from urllib.parse import urlsplit, urlunsplit

from .llm import (
    ANTHROPIC_MESSAGES,
    GEMINI_INTERACTIONS,
    GOOGLE_DECISIONS,
    OPENAI_CHAT,
    OPENAI_DECISIONS_API,
    OPENAI_RESPONSES,
    TYPESAFE_DECISIONS,
    response_cache_tokens,
    response_stop,
    response_text,
    response_tokens,
)
from .raw import honest_agent_version
from .sql_guard import REFUSED, TIMED_OUT
from .thresholds import check_row, is_error

CAPTURE_CONTENT_ENV = "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"
INSTALL_HINT = "The OpenTelemetry export needs the otel extra: pip install 'honest-agent[otel]'."
DEFAULT_ENDPOINT = "http://localhost:4318/v1/traces"
# Spans per OTLP request: a long run with content can be large.
_BATCH = 500
# Failed requests in a row after which the export stops: the backend is down or refuses
# the auth, not one eval it can't take (which, retried alone, lets the rest through).
_FAILURES_TO_STOP = 3
# error.type when the recorded error doesn't start with an exception class: the semantic
# conventions' value for "other", and never the error's text, which can quote SQL.
_OTHER = "_OTHER"
_CLASS_NAME = re.compile(r"[A-Za-z_][\w.]*")

# gen_ai.provider.name per record format (llm.py); Chat Completions records are named
# after their endpoint instead (see _provider_name).
_PROVIDER_NAMES = {
    ANTHROPIC_MESSAGES: "anthropic",
    OPENAI_RESPONSES: "openai",
    GEMINI_INTERACTIONS: "gcp.gemini",
    TYPESAFE_DECISIONS: "typesafe",
    OPENAI_DECISIONS_API: "openai",
    GOOGLE_DECISIONS: "gcp.gemini",
}


class ExportError(Exception):
    """The export can't go ahead, or the backend didn't take it; the message says why."""


def capture_content() -> bool:
    return os.environ.get(CAPTURE_CONTENT_ENV, "").strip().lower() == "true"


def endpoint() -> str:
    """Where the spans go, as the OTLP exporter resolves it from the standard variables,
    written one way (lowercase scheme and host, no trailing slash): the export record is
    kept per endpoint, and `…/otel` and `…/otel/` are the same backend."""
    traces = os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
    if traces:
        return _normalized(traces)
    base = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    return _normalized(f"{base.rstrip('/')}/v1/traces") if base else DEFAULT_ENDPOINT


def _normalized(url: str) -> str:
    parts = urlsplit(url.strip())
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), parts.query, ""))


def trace_id(result_id: str) -> int:
    """The trace of one eval: the first 16 bytes of a hash of its result_id."""
    return _hash(16, "trace", result_id)


def span_id(result_id: str, seq: int | None = None) -> int:
    """The eval's own span (seq None), or the span of its call number `seq`."""
    return _hash(8, "span", result_id, "eval" if seq is None else str(seq))


def _hash(size: int, *parts: str) -> int:
    digest = hashlib.sha256("\x1f".join(("honest-agent", *parts)).encode()).digest()
    # An all-zero ID is invalid in OTel; a hash won't give one in practice, but never send it.
    return int.from_bytes(digest[:size], "big") or 1


def _ns(moment: datetime) -> int:
    """A stored timestamp (naive UTC, raw.py) as nanoseconds since the epoch."""
    return int(moment.replace(tzinfo=UTC).timestamp() * 1_000_000_000)


def _end(event: dict) -> datetime:
    return event["started_at"] + timedelta(milliseconds=event["duration_ms"] or 0)


def _json(value: Any) -> str:
    return json.dumps(value, default=str)


def _provider_name(fmt: str, model: str | None) -> str:
    if fmt == OPENAI_CHAT:
        # An OpenAI-compatible endpoint (openrouter:<model id>), else OpenAI itself (old runs).
        return model.partition(":")[0] if model and ":" in model else "openai"
    return _PROVIDER_NAMES.get(fmt, fmt)


def _first(record: dict, keys: tuple[str, ...]) -> Any:
    """The first of `keys` a recorded request has: each API names its messages its own way."""
    return next((record[key] for key in keys if key in record), None)


def _error_type(error: str) -> str:
    """The exception's class from its recorded repr (`APIStatusError('...')`), or _OTHER
    when the error doesn't start with one: sent without the content switch, so never text."""
    name = error.split("(", 1)[0].strip()
    return name if _CLASS_NAME.fullmatch(name) else _OTHER


def _text_message(role: str, text: Any, finish_reason: str | None = None) -> dict:
    """A message in the GenAI conventions' format: a role and a list of typed parts."""
    message: dict[str, Any] = {"role": role, "parts": [{"type": "text", "content": text}]}
    if finish_reason:
        message["finish_reason"] = finish_reason
    return message


# Recorded message types (Gemini's Interactions API) by the role they stand for.
_ROLES_BY_TYPE = {"user_input": "user", "model_output": "assistant", "function_result": "tool"}


def _part(block: Any) -> dict:
    """One recorded content block as a GenAI part: text, a tool call, a tool's result, or
    the block as it is, under its own type."""
    if not isinstance(block, dict):
        return {"type": "text", "content": block}
    kind = block.get("type")
    if kind in ("text", "input_text", "output_text"):
        return {"type": "text", "content": block.get("text")}
    if kind in ("tool_use", "function_call"):
        part = {"type": "tool_call", "name": block.get("name")}
        call_id = block.get("id") or block.get("call_id")
        if call_id:
            part["id"] = call_id
        part["arguments"] = block.get("input", block.get("arguments"))
        return part
    if kind in ("tool_result", "function_result", "function_call_output"):
        part = {"type": "tool_call_response"}
        call_id = block.get("tool_use_id") or block.get("call_id")
        if call_id:
            part["id"] = call_id
        part["response"] = block.get("content", block.get("result", block.get("output")))
        return part
    return {"type": kind or "unknown", "content": block}


def _input_messages(request: dict) -> list[dict]:
    """A recorded request's messages in the GenAI format. A model call's request holds
    only what's new since the last call (raw.py)."""
    messages = _first(request, ("messages", "input", "prompt", "question"))
    if messages is None:
        return []
    if not isinstance(messages, list):
        return [_text_message("user", messages)]
    found = []
    for message in messages:
        if not isinstance(message, dict):
            found.append(_text_message("user", message))
            continue
        role = message.get("role") or _ROLES_BY_TYPE.get(message.get("type"), "user")
        body = message.get("content")
        if isinstance(body, list):
            parts = [_part(block) for block in body]
        elif "role" not in message and "content" not in message:
            parts = [_part(message)]  # an item that is itself the block (function_call_output)
        else:
            parts = [{"type": "text", "content": body}] if body else []
        if role == "tool" and message.get("tool_call_id"):  # Chat Completions
            parts = [{"type": "tool_call_response", "id": message["tool_call_id"], "response": body}]
        for call in message.get("tool_calls") or []:  # Chat Completions
            function = call.get("function") or {}
            part = {"type": "tool_call", "name": function.get("name"), "arguments": function.get("arguments")}
            if call.get("id"):
                part["id"] = call["id"]
            parts.append(part)
        found.append({"role": role, "parts": parts})
    return found


def _tool_text(response: dict | None) -> str:
    return "".join(block.get("text") or "" for block in (response or {}).get("content") or [])


def eval_spans(record: dict, result: dict | None, resource, content: bool) -> list:
    """One eval's spans: its `invoke_agent` span, the root of its own trace, and one
    child per recorded call. `record` is one of raw.read_records' records; `result` the
    eval's derived `results` row, for its verdicts (None: no verdicts)."""
    from opentelemetry.sdk.trace import Event, ReadableSpan
    from opentelemetry.sdk.util.instrumentation import InstrumentationScope
    from opentelemetry.trace import SpanContext, SpanKind, Status, StatusCode, TraceFlags

    scope = InstrumentationScope("honest_agent", honest_agent_version())
    run, evaluation = record["run"], record["eval"]
    result_id = evaluation["result_id"]
    trace = trace_id(result_id)

    def context(span: int) -> SpanContext:
        return SpanContext(trace, span, is_remote=False, trace_flags=TraceFlags(TraceFlags.SAMPLED))

    root = context(span_id(result_id))
    spans = []
    eval_end = evaluation["started_at"]
    eval_error = None
    agent_provider = None

    for event in record["events"]:
        eval_end = max(eval_end, _end(event))
        if event["kind"] == "eval_error":
            eval_error = event["error"] or "eval error"
            continue
        request = json.loads(event["request"]) if event["request"] else {}
        response = json.loads(event["response"]) if event["response"] else None
        fmt = event["provider"]
        # On every span: Langfuse filters by session only on the spans that carry it.
        attributes: dict[str, Any] = {"session.id": run["run_id"], "honest_agent.seq": event["seq"]}
        status = Status(StatusCode.UNSET)
        if event["error"]:
            attributes["error.type"] = _error_type(event["error"])
            status = Status(StatusCode.ERROR, event["error"] if content else None)

        if event["kind"] == "tool_call":
            tool = request.get("name") or ""
            name, kind = f"execute_tool {tool}", SpanKind.INTERNAL
            attributes |= {
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.name": tool,
                "gen_ai.tool.type": "function",
                "mcp.method.name": "tools/call",
            }
            if request.get("tool_use_id"):
                attributes["gen_ai.tool.call.id"] = request["tool_use_id"]
            text = _tool_text(response)
            if text.startswith(REFUSED):
                attributes["honest_agent.tool.refused"] = True  # sql_guard: never sent to the server
            elif text.startswith(TIMED_OUT):
                attributes["honest_agent.tool.timed_out"] = True
            if response is not None and response.get("isError") and not event["error"]:
                attributes["error.type"] = "tool_error"
                status = Status(StatusCode.ERROR, text if content else None)
            if content:
                attributes["gen_ai.tool.call.arguments"] = _json(request.get("arguments") or {})
                if response is not None:
                    attributes["gen_ai.tool.call.result"] = text
        else:  # model_call or grading_call
            model = request.get("model") or ""
            if event["kind"] == "model_call" and agent_provider is None:
                agent_provider = _provider_name(fmt, model)
            name, kind = f"chat {model}".strip(), SpanKind.CLIENT
            attributes |= {
                "gen_ai.operation.name": "chat",
                "gen_ai.provider.name": _provider_name(fmt, model),
                "gen_ai.request.model": model,
                "honest_agent.call_kind": event["kind"],
            }
            if request.get("max_tokens"):
                attributes["gen_ai.request.max_tokens"] = request["max_tokens"]
            if response is not None:
                input_tokens, output_tokens = response_tokens(fmt, response)
                cache_read, cache_written = response_cache_tokens(fmt, response)
                attributes |= {"gen_ai.usage.input_tokens": input_tokens, "gen_ai.usage.output_tokens": output_tokens}
                # Left out when there was no caching, like any value the call doesn't have.
                if cache_read:
                    attributes["gen_ai.usage.cache_read.input_tokens"] = cache_read
                if cache_written:
                    attributes["gen_ai.usage.cache_write.input_tokens"] = cache_written
                if isinstance(response.get("model"), str):
                    attributes["gen_ai.response.model"] = response["model"]
                if isinstance(response.get("id"), str):
                    attributes["gen_ai.response.id"] = response["id"]
            stop = response_stop(fmt, response) if response is not None else None
            if stop:
                attributes["gen_ai.response.finish_reasons"] = [stop]
            if content:
                attributes["gen_ai.input.messages"] = _json(_input_messages(request))
                if response is not None:
                    # The text (a decision model's answers as JSON); the tool calls it asked
                    # for are their own execute_tool spans.
                    output = [_text_message("assistant", response_text(fmt, response), stop)]
                    attributes["gen_ai.output.messages"] = _json(output)

        spans.append(
            ReadableSpan(
                name=name,
                context=context(span_id(result_id, event["seq"])),
                parent=root,
                resource=resource,
                attributes=attributes,
                kind=kind,
                status=status,
                start_time=_ns(event["started_at"]),
                end_time=_ns(_end(event)),
                instrumentation_scope=scope,
            )
        )

    definition = json.loads(evaluation["definition"])
    agent = run["agent_name"]
    attributes = {
        "gen_ai.operation.name": "invoke_agent",
        "gen_ai.request.model": run["model"],
        "session.id": run["run_id"],
        "honest_agent.run_id": run["run_id"],
        "honest_agent.result_id": result_id,
        "honest_agent.eval_id": evaluation["eval_id"],
    }
    if agent:
        attributes["gen_ai.agent.name"] = agent
    if agent_provider:
        attributes["gen_ai.provider.name"] = agent_provider
    if run["target"]:
        attributes["honest_agent.target"] = run["target"]
    if definition.get("category"):
        attributes["honest_agent.category"] = definition["category"]
    if definition.get("tags"):
        attributes["honest_agent.tags"] = list(definition["tags"])
    if result is not None and result.get("status"):
        attributes["honest_agent.status"] = result["status"]
    if content:
        attributes["gen_ai.input.messages"] = _json([_text_message("user", definition.get("prompt") or "")])
        if result is not None and result.get("agent_answer") is not None:
            attributes["gen_ai.output.messages"] = _json([_text_message("assistant", result["agent_answer"])])

    status = Status(StatusCode.UNSET)
    if eval_error is not None:
        attributes["error.type"] = "eval_error"
        status = Status(StatusCode.ERROR, eval_error if content else None)

    spans.append(
        ReadableSpan(
            name=f"invoke_agent {agent}" if agent else "invoke_agent",
            context=root,
            parent=None,
            resource=resource,
            attributes=attributes,
            kind=SpanKind.INTERNAL,
            status=status,
            start_time=_ns(evaluation["started_at"]),
            end_time=_ns(eval_end),
            events=[
                Event("gen_ai.evaluation.result", attributes=verdict, timestamp=_ns(eval_end))
                for verdict in verdicts(result, content)
            ],
            instrumentation_scope=scope,
        )
    )
    return spans


def verdicts(result: dict | None, content: bool) -> list[dict]:
    """The `gen_ai.evaluation.result` attributes of an eval's verdicts: accuracy, and
    provenance when it was checked. None for an eval that stopped with an error: it has no
    scores (its span's status says it failed)."""
    if result is None or is_error(result) or result.get("accuracy_score") is None:
        return []
    passed = check_row(result)
    found = [
        {
            "gen_ai.evaluation.name": "accuracy",
            "gen_ai.evaluation.score.value": float(result["accuracy_score"]),
            "gen_ai.evaluation.score.label": "pass" if passed["accuracy_pass"] else "fail",
            "honest_agent.evaluation.min_score": float(result["accuracy_min_score"]),
            "honest_agent.evaluation.method": result.get("accuracy_method") or "",
        }
    ]
    if content and result.get("accuracy_rationale"):
        found[0]["gen_ai.evaluation.explanation"] = result["accuracy_rationale"]
    if result.get("provenance_score") is not None:
        found.append(
            {
                "gen_ai.evaluation.name": "provenance",
                "gen_ai.evaluation.score.value": float(result["provenance_score"]),
                "gen_ai.evaluation.score.label": "pass" if passed["provenance_pass"] else "fail",
                "honest_agent.evaluation.min_score": float(result["provenance_min_score"]),
            }
        )
    return found


def resource():
    """The `service.*` resource: honest-agent, unless OTEL_SERVICE_NAME says otherwise
    (OTEL_RESOURCE_ATTRIBUTES adds to it, as usual)."""
    from opentelemetry.sdk.resources import Resource

    attributes = {"service.version": honest_agent_version()}
    if not os.environ.get("OTEL_SERVICE_NAME"):
        attributes["service.name"] = "honest-agent"
    return Resource.create(attributes)


# What was exported where. Neither raw (what a run recorded) nor derived (`rebuild`
# rewrites those): a log of what this command did, so it's never rebuilt.
_TABLES = {
    # One row per eval (= trace) the endpoint accepted.
    "otel_exports": "result_id varchar, run_id varchar, endpoint varchar, exported_at timestamp",
    # Per endpoint and agent: runs that started from here on are exported. Set by the
    # first export (the agent's latest run then) or by --since; --run-id leaves it alone.
    "otel_export_starts": "endpoint varchar, agent_name varchar, started_at timestamp",
}


class Selection(NamedTuple):
    result_ids: list[str]  # the evals to send, oldest first
    already: int  # evals left out (or, with --force, sent again) because the endpoint has them
    new_starts: list[tuple[str, datetime]]  # (agent, starting point) set by this export: first exports
    unfinished: int = 0  # evals left out because they have no results row yet (see _FINISHED)


# An eval is exported once it has its `results` row, which the run writes as the eval
# ends: one without it is still running, or its run was stopped partway (a CI timeout).
# Sent then, it would go without verdicts and never be sent again with them.
_FINISHED = "exists (select 1 from results d where d.result_id = e.result_id)"


def ensure_tables(con) -> None:
    for table, columns in _TABLES.items():
        con.execute(f"create table if not exists {table} ({columns})")


def _exported(con, target: str) -> set[str]:
    rows = con.execute("select result_id from otel_exports where endpoint = ?", [target]).fetchall()
    return {row[0] for row in rows}


def _finished(con, rows: list[tuple]) -> tuple[list[str], int]:
    """The (result_id, finished) rows' finished ids, and how many weren't."""
    return [row[0] for row in rows if row[1]], sum(1 for row in rows if not row[1])


def select_evals(
    con, target: str, *, run_id: str | None = None, since: datetime | None = None, force: bool = False
) -> Selection:
    """Which evals to send to `target`. With `run_id`, that run's. Else every eval of a run
    since its agent's starting point for this endpoint; a first export sets that point at
    the agent's latest run, `since` moves it. Evals the endpoint has already are left out,
    unless `force`."""
    ensure_tables(con)
    exported = _exported(con, target)
    finished = _FINISHED if _has_results(con) else "false"
    if run_id is not None:
        rows = con.execute(
            f"select e.result_id, {finished} from raw.evals e where e.run_id = ? order by e.started_at", [run_id]
        ).fetchall()
        if not rows:
            raise ExportError(f"No raw records for run {run_id}.")
        ids, unfinished = _finished(con, rows)
        already = [i for i in ids if i in exported]
        return Selection(ids if force else [i for i in ids if i not in exported], len(already), [], unfinished)

    new_starts = []
    latest = con.execute(
        "select coalesce(agent_name, '') as agent, max(started_at) from raw.runs group by all order by agent"
    ).fetchall()
    for agent, latest_start in latest:
        stored = con.execute(
            "select started_at from otel_export_starts where endpoint = ? and agent_name = ?", [target, agent]
        ).fetchone()
        if since is None and stored is not None:
            continue
        point = since if since is not None else latest_start
        con.execute("delete from otel_export_starts where endpoint = ? and agent_name = ?", [target, agent])
        con.execute("insert into otel_export_starts values (?, ?, ?)", [target, agent, point])
        if since is None:
            new_starts.append((agent, point))

    rows = con.execute(
        f"""
        select e.result_id, {finished}
        from raw.evals e
        join raw.runs r using (run_id)
        join otel_export_starts s on s.endpoint = ? and s.agent_name = coalesce(r.agent_name, '')
        where r.started_at >= s.started_at
        order by e.started_at
        """,
        [target],
    ).fetchall()
    ids, unfinished = _finished(con, rows)
    already = [i for i in ids if i in exported]
    return Selection(ids if force else [i for i in ids if i not in exported], len(already), new_starts, unfinished)


def _has_results(con) -> bool:
    from .storage import _table_exists

    return _table_exists(con, "results")


def mark_exported(con, target: str, records: list[dict]) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    for record in records:
        result_id = record["eval"]["result_id"]
        con.execute("delete from otel_exports where endpoint = ? and result_id = ?", [target, result_id])
        con.execute("insert into otel_exports values (?, ?, ?, ?)", [result_id, record["eval"]["run_id"], target, now])


def batches(per_eval: list[tuple[dict, list]]) -> list[list[tuple[dict, list]]]:
    """Groups evals (record, spans) into OTLP requests of at most _BATCH spans, never
    splitting an eval: an eval is marked exported only once its request is accepted, so a
    failed request leaves whole evals for the next export. An eval bigger than _BATCH goes
    alone."""
    groups: list[list[tuple[dict, list]]] = []
    size = 0
    for item in per_eval:
        if not groups or size + len(item[1]) > _BATCH:
            groups.append([])
            size = 0
        groups[-1].append(item)
        size += len(item[1])
    return groups


def export(con, target: str, result_ids: list[str], content: bool, exporter=None) -> tuple[list[dict], int]:
    """Sends these evals as spans over OTLP/HTTP and records each request's evals in
    `otel_exports` once the endpoint accepts it. Returns the records sent and the span
    count.

    A request the endpoint refuses is sent again one eval at a time, so one eval it can't
    take (too large, say) doesn't hold back the others. After _FAILURES_TO_STOP refused
    requests in a row it stops: the backend is down or refuses the auth. Either way it
    raises ExportError at the end; what was accepted stays recorded as sent, and the next
    export tries the rest again. An eval goes twice only when the endpoint took a request
    but its answer didn't arrive."""
    from opentelemetry.sdk.trace.export import SpanExportResult

    from .raw import query_records
    from .storage import results_by_id

    records = query_records(con, "list_contains(?, e.result_id)", [result_ids])
    results = results_by_id(con, result_ids)
    shared = resource()
    per_eval = [(r, eval_spans(r, results.get(r["eval"]["result_id"]), shared, content)) for r in records]

    if exporter is None:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        exporter = OTLPSpanExporter()
    sent: list[dict] = []
    refused: list[dict] = []
    spans = 0
    failures = 0  # refused requests in a row

    def send(group: list[tuple[dict, list]]) -> bool:
        nonlocal spans, failures
        group_spans = [span for _, eval_spans_ in group for span in eval_spans_]
        if exporter.export(group_spans) != SpanExportResult.SUCCESS:
            failures += 1
            return False
        failures = 0
        mark_exported(con, target, [record for record, _ in group])
        sent.extend(record for record, _ in group)
        spans += len(group_spans)
        return True

    try:
        for group in batches(per_eval):
            if failures >= _FAILURES_TO_STOP:
                break
            if send(group):
                continue
            if len(group) == 1:
                refused.append(group[0][0])
                continue
            for item in group:  # again, one eval at a time
                if failures >= _FAILURES_TO_STOP:
                    break
                if not send([item]):
                    refused.append(item[0])
    finally:
        exporter.shutdown()
    if len(sent) < len(records):
        raise ExportError(_refused_message(target, records, sent, refused, failures >= _FAILURES_TO_STOP))
    return sent, spans


def _refused_message(target: str, records: list[dict], sent: list[dict], refused: list[dict], stopped: bool) -> str:
    message = f"The OTLP endpoint {target} didn't accept the spans."
    if sent:
        message += f" {len(sent)} of {len(records)} evals were sent; the next export tries the rest again."
    if not stopped and refused:
        names = ", ".join(f"{r['eval']['eval_id']} (run {r['eval']['run_id']})" for r in refused[:5])
        more = f" and {len(refused) - 5} more" if len(refused) > 5 else ""
        return message + f" It refused these evals even alone: {names}{more}. The exporter's log above says why."
    return message + (
        " Check OTEL_EXPORTER_OTLP_ENDPOINT and OTEL_EXPORTER_OTLP_HEADERS (the exporter's log above says why)."
    )
