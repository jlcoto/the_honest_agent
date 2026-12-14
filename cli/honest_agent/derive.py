"""Builds the derived tables (`results`, `tool_calls`, `traces`) from the raw layer
(raw.py). `run` derives each eval as soon as it ends; `rebuild` re-derives past
runs after this code changes, e.g. a new scoring rule.

Deriving never calls a model: the answer, the conversation and both scores come
from what the run recorded, using the settings and eval definition stored with it,
so re-deriving an unchanged run gives the same rows.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from .eval_loader import EvalDefinition
from .grading import CUT_OFF_REPLY, STEP_LIMIT, Grade, decision_grade, score
from .llm import (
    ANTHROPIC_MESSAGES,
    DECISION_FORMATS,
    GEMINI_INTERACTIONS,
    OPENAI_CHAT,
    OPENAI_RESPONSES,
    UnknownFormat,
    decision_answer,
    function_calls,
    gemini_function_calls,
    response_cache_tokens,
    response_stop,
    response_text,
    response_tokens,
    served_model,
)
from .models import COMPATIBLE, provider_for, split_endpoint
from .openai_agent_runner import invalid_arguments
from .prices import Price, call_cost
from .provenance import check_provenance
from .raw import honest_agent_version
from .sql_capture import extract_sql_calls
from .sql_guard import TIMED_OUT
from .thresholds import EVAL_ERROR

_TIME = "%Y-%m-%d %H:%M:%S"


class Derived(NamedTuple):
    row: dict  # one `results` row + its trace and SQL calls, the shape storage.write_derived takes
    unparsed: list[str]  # SQL that couldn't be parsed, so it didn't count toward provenance
    timed_out: int  # tool calls stopped by tool_timeout


def _wants_tools(event: dict) -> bool:
    fmt, response = event["provider"], event["response"]
    if fmt == ANTHROPIC_MESSAGES:
        return any(block.get("type") == "tool_use" for block in response.get("content", []))
    if fmt == OPENAI_RESPONSES:
        return bool(function_calls(response))
    if fmt == OPENAI_CHAT:
        return bool(response["choices"][0]["message"].get("tool_calls"))
    if fmt == GEMINI_INTERACTIONS:
        return bool(gemini_function_calls(response))
    raise UnknownFormat(fmt)


def _tool_result(event: dict) -> dict:
    """A tool call's result in the shared format: its text, and whether it failed."""
    if event["error"]:
        content, is_error = event["error"], True
    else:
        blocks = event["response"].get("content", [])
        content = "\n".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        is_error = bool(event["response"].get("isError"))
    return {
        "type": "tool_result",
        "tool_use_id": event["request"]["tool_use_id"],
        "content": content,
        "is_error": is_error,
    }


def _assistant_content(event: dict) -> list[dict]:
    """A model reply in the shared format: Claude's content blocks as they came; OpenAI's
    message (Chat Completions) or output items (Responses API), and Gemini's steps,
    converted to the same text and tool_use blocks. OpenAI's reasoning isn't shown: it
    comes encrypted; nor are Gemini's thought summaries, for the same trace either way."""
    fmt, response = event["provider"], event["response"]
    if fmt == ANTHROPIC_MESSAGES:
        return response.get("content", [])
    if fmt == OPENAI_RESPONSES:
        blocks = []
        for item in response.get("output") or []:
            if item.get("type") == "message":
                parts = item.get("content") or []
                blocks += [{"type": "text", "text": p["text"]} for p in parts if p.get("type") == "output_text"]
            elif item.get("type") == "function_call":
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": item["call_id"],
                        "name": item["name"],
                        "input": json.loads(item.get("arguments") or "{}"),
                    }
                )
        return blocks
    if fmt == OPENAI_CHAT:
        message = response["choices"][0]["message"]
        text = [{"type": "text", "text": message["content"]}] if message.get("content") else []
        return text + [
            {
                "type": "tool_use",
                "id": call["id"],
                "name": call["function"]["name"],
                "input": _arguments(call["function"]["arguments"]),
            }
            for call in message.get("tool_calls") or []
        ]
    if fmt == GEMINI_INTERACTIONS:
        blocks = []
        for step in response.get("steps") or []:
            if step.get("type") == "model_output":
                parts = step.get("content") or []
                blocks += [{"type": "text", "text": p["text"]} for p in parts if p.get("type") == "text"]
            elif step.get("type") == "function_call":
                blocks.append(
                    {"type": "tool_use", "id": step["id"], "name": step["name"], "input": step.get("arguments") or {}}
                )
        return blocks
    raise UnknownFormat(fmt)


def _arguments(raw: str | None) -> dict:
    """A Chat Completions tool call's arguments; ones that aren't valid JSON (the run
    answered them with a failed tool call) kept as the model wrote them."""
    try:
        return json.loads(raw or "{}")
    except json.JSONDecodeError:
        return invalid_arguments(raw)


def step_details(events: list[dict], price: Price | None = None, bills: bool = False) -> dict:
    """What the conversation doesn't hold, for the report's Trace: each step's (model
    call's) tokens, cost (billed when `bills`, else estimated; None without a price),
    duration and stop reason, in order, and each tool call's duration by its tool_use id."""
    steps = []
    for event in events:
        if event["kind"] == "model_call" and event["response"] is not None:
            tokens = response_tokens(event["provider"], event["response"])
            steps.append(
                {
                    "input_tokens": tokens[0],
                    "output_tokens": tokens[1],
                    "cost_usd": call_usd(price, event["provider"], event["response"], bills),
                    "duration_ms": event["duration_ms"],
                    "stop_reason": response_stop(event["provider"], event["response"]),
                    **served(event["provider"], event["response"], bills),
                }
            )
    tool_ms = {
        event["request"]["tool_use_id"]: event["duration_ms"] for event in events if event["kind"] == "tool_call"
    }
    return {"steps": steps, "tool_ms": tool_ms}


def billed_cost(fmt: str, response: dict) -> float | None:
    """The cost an endpoint billed for a call, when its response says (OpenRouter's
    `usage.cost`); None when it doesn't."""
    if fmt != OPENAI_CHAT:
        return None
    cost = (response.get("usage") or {}).get("cost")
    return float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None


def bills(settings: dict, model: str | None) -> bool:
    """Whether `model`'s calls cost what its endpoint billed: only on an endpoint the run
    saved as reporting cost (OpenRouter). Another server's `usage.cost` isn't trusted."""
    if not model or provider_for(model) != COMPATIBLE:
        return False
    endpoint = (settings.get("endpoints") or {}).get(split_endpoint(model)[0]) or {}
    return bool(endpoint.get("reports_cost"))


def call_usd(price: Price | None, fmt: str, response: dict, bills: bool = False) -> float | None:
    """A call's cost in USD: what the endpoint billed, when it `bills` and the response
    says; else estimated at `price`; None with neither."""
    billed = billed_cost(fmt, response) if bills else None
    if billed is not None:
        return billed
    return call_cost(price, fmt, response) if price else None


def served(fmt: str, response: dict, bills: bool = False) -> dict:
    """Which host and model an endpoint served a call from, when it says (OpenRouter routes
    one model id to different hosts, so runs can differ by where they ran), and whether
    its cost is what the endpoint billed rather than an estimate."""
    if fmt != OPENAI_CHAT:
        return {}
    details = {"served_by": response.get("provider"), "served_model": response.get("model")}
    return {key: value for key, value in details.items() if value} | {
        "billed": bills and billed_cost(fmt, response) is not None
    }


def _thinking_tokens(fmt: str, response: dict) -> int | None:
    """Output tokens the model spent thinking, when the provider reports them."""
    usage = response.get("usage") or {}
    if fmt == ANTHROPIC_MESSAGES:
        return (usage.get("output_tokens_details") or {}).get("thinking_tokens")
    if fmt == OPENAI_RESPONSES:
        return (usage.get("output_tokens_details") or {}).get("reasoning_tokens")
    if fmt == OPENAI_CHAT:
        return (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
    if fmt == GEMINI_INTERACTIONS:
        return usage.get("total_thought_tokens")
    raise UnknownFormat(fmt)


def grading_details(event: dict | None, bills: bool = False) -> dict | None:
    """What the report's Grading card shows about the grading call: its model, its full
    reply, its tokens (and how many went to thinking), its duration, why it stopped, and
    its token limit. For a decision model: the question it answered, its P(yes), its
    confidence where the provider gives one, and the model that answered when the
    response names it. None when there was no grading call (contains)."""
    if event is None or event["response"] is None:
        return None
    fmt, response = event["provider"], event["response"]
    tokens = response_tokens(fmt, response)
    if fmt in DECISION_FORMATS:
        probability, confidence = decision_answer(fmt, response)
        return {
            "kind": "decision",
            "model": event["request"].get("model"),
            "served_model": served_model(fmt, response),
            "question": event["request"].get("question"),
            "reply": response_text(fmt, response),
            "probability": probability,
            "confidence": confidence,
            "input_tokens": tokens[0],
            "output_tokens": tokens[1],
            "duration_ms": event["duration_ms"],
        }
    return {
        "model": event["request"].get("model"),
        "reply": response_text(fmt, response),
        "stop_reason": response_stop(fmt, response),
        "max_tokens": event["request"].get("max_tokens"),
        "input_tokens": tokens[0],
        "output_tokens": tokens[1],
        "thinking_tokens": _thinking_tokens(fmt, response),
        "duration_ms": event["duration_ms"],
        **served(fmt, response, bills),
    }


def conversation(prompt: str, events: list[dict]) -> list[dict]:
    """The agent's conversation in the one format sql_capture, the report and `logs` read:
    the prompt, each model reply, and each batch of tool results as a user turn."""
    trace: list[dict] = [{"role": "user", "content": prompt}]
    for event in events:
        if event["kind"] == "model_call" and event["response"] is not None:
            trace.append({"role": "assistant", "content": _assistant_content(event)})
        elif event["kind"] == "tool_call":
            if trace[-1]["role"] == "user" and isinstance(trace[-1]["content"], list):
                trace[-1]["content"].append(_tool_result(event))
            else:
                trace.append({"role": "user", "content": [_tool_result(event)]})
    return trace


# Why a reply stopped when the model hit its output cap: Anthropic's and OpenAI's words
# (Chat Completions, then the Responses API). Gemini's `incomplete` reads as max_tokens.
_CUT_OFF_STOPS = ("max_tokens", "length", "max_output_tokens")
CUT_OFF_ANSWER = "[honest-agent error] The agent's reply was cut off at its token limit"


def cut_off(event: dict) -> bool:
    """Whether a recorded model or grading call stopped at its output cap."""
    return response_stop(event["provider"], event["response"]) in _CUT_OFF_STOPS


def _limit(event: dict) -> str:
    cap = event["request"].get("max_tokens")
    return f" ({cap} tokens)" if cap else ""


def agent_answer(events: list[dict], max_tool_steps: int) -> tuple[str, bool]:
    """(the agent's final answer, whether it ran out of steps). The answer is the
    text of its last reply; a last reply still asking for tools means the loop ran out,
    and one cut off at its token limit is reported as such rather than graded as an answer."""
    replies = [e for e in events if e["kind"] == "model_call" and e["response"] is not None]
    if replies and cut_off(replies[-1]):
        return f"{CUT_OFF_ANSWER}{_limit(replies[-1])} before it finished. See agent_trace for detail.", False
    if not replies or _wants_tools(replies[-1]):
        return (
            f"[honest-agent error] Exceeded max_tool_steps={max_tool_steps} without a final answer -- "
            "the agent was still requesting tools on the last step. See agent_trace for detail.",
            True,
        )
    last = replies[-1]
    return response_text(last["provider"], last["response"]).strip(), False


def _end(event: dict) -> datetime:
    return event["started_at"] + timedelta(milliseconds=event["duration_ms"] or 0)


def _read(con, result_id: str) -> tuple[dict, dict, list[dict]]:
    run_cols = ["run_id", "agent_name", "model", "judge_model", "settings"]
    eval_cols = ["result_id", "run_id", "eval_id", "definition", "started_at"]
    eval_row = con.execute(f"select {', '.join(eval_cols)} from raw.evals where result_id = ?", [result_id]).fetchone()
    if eval_row is None:
        raise ValueError(f"No raw record for result {result_id}")
    evaluation = dict(zip(eval_cols, eval_row, strict=True))
    run_row = con.execute(f"select {', '.join(run_cols)} from raw.runs where run_id = ?", [evaluation["run_id"]])
    run = dict(zip(run_cols, run_row.fetchone(), strict=True))
    event_cols = ["seq", "kind", "provider", "started_at", "duration_ms", "request", "response", "error"]
    events = [
        dict(zip(event_cols, row, strict=True))
        for row in con.execute(
            f"select {', '.join(event_cols)} from raw.events where result_id = ? order by seq", [result_id]
        ).fetchall()
    ]
    for event in events:
        for key in ("request", "response"):
            event[key] = json.loads(event[key]) if event[key] is not None else None
    return run, evaluation, events


def _timed_out(event: dict) -> bool:
    """Whether this is a tool call that tool_timeout stopped (sql_guard.py)."""
    if event["kind"] != "tool_call" or not event["response"]:
        return False
    return any((block.get("text") or "").startswith(TIMED_OUT) for block in event["response"].get("content") or [])


def recorded_answer(con, result_id: str) -> tuple[str, bool]:
    """The agent's answer as recorded so far, for `run` to grade: (answer, ran out of steps)."""
    run, _, events = _read(con, result_id)
    agent_events = [e for e in events if e["kind"] in ("model_call", "tool_call")]
    return agent_answer(agent_events, json.loads(run["settings"])["max_tool_steps"])


def _price(settings: dict, model: str) -> Price | None:
    """The price the run saved for `model`; None when it had none (or the run is from
    before prices were saved)."""
    saved = (settings.get("prices") or {}).get("models", {}).get(model)
    if saved is None:
        return None
    return Price.from_dict({k: v for k, v in saved.items() if k != "source"})


def _cost(settings: dict, model: str, responses: list[tuple[str, dict]]) -> float | None:
    """USD for these calls: each one's billed cost where `model`'s endpoint bills (see
    `bills`), else estimated at the price the run saved for `model`; None when any call
    has neither."""
    price = _price(settings, model)
    costs = [call_usd(price, provider, response, bills(settings, model)) for provider, response in responses]
    if not costs:
        return 0.0 if price else None
    return None if None in costs else sum(costs)


def derive_result(con, result_id: str) -> Derived:
    """One result's derived rows, from its raw record alone."""
    run, evaluation, events = _read(con, result_id)
    error = next((e["error"] for e in events if e["kind"] == "eval_error"), None)
    settings = json.loads(run["settings"])
    definition = EvalDefinition(**json.loads(evaluation["definition"]))

    agent_events = [e for e in events if e["kind"] in ("model_call", "tool_call")]
    answer, hit_step_limit = agent_answer(agent_events, settings["max_tool_steps"])
    if error is not None and hit_step_limit:
        # Stopped mid-loop, not out of steps: there's no answer (an error while grading keeps it).
        answer, hit_step_limit = None, False
    trace = conversation(definition.prompt, agent_events)

    # A grading call that failed has no reply; the eval stopped there with an error.
    grading = next((e for e in events if e["kind"] == "grading_call" and e["response"] is not None), None)
    reply = response_text(grading["provider"], grading["response"]) if grading else None
    # The model that graded, as the grading call asked for it: per eval, since a run can
    # grade extract_match and llm_judge evals with different models.
    grading_model = grading["request"]["model"] if grading else None
    decision = grading is not None and grading["provider"] in DECISION_FORMATS
    if error is not None:
        grade = Grade(None, f"{EVAL_ERROR}{error}", None)
    elif hit_step_limit:
        # Nothing to grade. Runs before this made a grading call anyway: its cost still
        # counts, its grade isn't used.
        grade = Grade(0.0, STEP_LIMIT, None)
    elif decision:
        probability, _ = decision_answer(grading["provider"], grading["response"])
        grade = decision_grade(probability, definition.accuracy_min_score)
    elif grading and cut_off(grading):
        grade = Grade(0.0, f"{CUT_OFF_REPLY}{_limit(grading)}", None)
    else:
        grade = score(
            definition.grading_method,
            answer,
            definition.expected_answer,
            reply,
            definition.tolerance,
            definition.tolerance_percent,
        )

    sql_calls = extract_sql_calls(trace, definition.sql_fields, settings.get("ignore_tools", []))
    # Only SQL the agent sent and that ran counts toward provenance: a query that
    # errored read nothing, and SQL a tool generated (e.g. Cortex Analyst) may never have run.
    provenance = check_provenance(
        [call["sql"] for call in sql_calls if not call["is_error"] and not call["generated"]],
        definition.expected_sources,
        definition.expected_database,
        definition.expected_schema,
        settings.get("default_database"),
        settings.get("default_schema"),
    )
    if error is not None:
        # No score for an eval that didn't finish, but the sources it read are still a record.
        provenance = provenance._replace(score=None)

    agent_responses = [
        (e["provider"], e["response"]) for e in agent_events if e["kind"] == "model_call" and e["response"] is not None
    ]
    agent_tokens = [response_tokens(provider, response) for provider, response in agent_responses]
    agent_bills = bills(settings, run["model"])
    agent_cache = [response_cache_tokens(provider, response) for provider, response in agent_responses]
    grading_tokens = response_tokens(grading["provider"], grading["response"]) if grading else (0, 0)
    latency_ms = (
        int((max(_end(e) for e in agent_events) - agent_events[0]["started_at"]).total_seconds() * 1000)
        if agent_events
        else None
    )
    row: dict[str, Any] = {
        # -- results --
        "result_id": result_id,
        "run_id": evaluation["run_id"],
        "run_timestamp": evaluation["started_at"].strftime(_TIME),
        "finished_at": max((_end(e) for e in events), default=evaluation["started_at"]).strftime(_TIME),
        "eval_id": definition.eval_id,
        "eval_title": definition.title,
        "prompt": definition.prompt,
        "category": definition.category,
        "tags": definition.tags,
        "expected_answer": definition.expected_answer,
        "agent_answer": answer,
        "tools_used": [e["request"]["name"] for e in agent_events if e["kind"] == "tool_call"],
        "accuracy_score": grade.score,
        # A decision model's P(yes) that the answer is correct; accuracy_score is its pass/fail.
        "accuracy_confidence": grade.confidence,
        "accuracy_method": definition.grading_method,
        # The model that graded the answer; `contains` uses none.
        "grading_model": grading_model,
        # The effort the grading call sent: none for a decision model, or a model that
        # takes no effort setting.
        "grading_effort": grading["request"].get("effort") if grading else None,
        "accuracy_rationale": grade.rationale,
        "extracted_answer": grade.extracted_answer,
        "accuracy_tolerance": definition.tolerance,
        "accuracy_tolerance_percent": definition.tolerance_percent,
        "accuracy_min_score": definition.accuracy_min_score,
        "provenance_score": provenance.score,
        "queried_sources": [source._asdict() for source in provenance.queried_sources],
        "expected_sources": definition.expected_sources,
        "expected_database": definition.expected_database,
        "expected_schema": definition.expected_schema,
        # No threshold for a check that didn't happen (see check_provenance).
        "provenance_min_score": definition.provenance_min_score if provenance.score is not None else None,
        "model_name": run["model"],
        "effort": settings.get("effort"),
        "agent_name": run["agent_name"],
        "latency_ms": latency_ms,
        # One step is one model call and the tool calls it asks for; a call that failed (the
        # eval stopped with an error) isn't one.
        "steps": len(agent_responses),
        "max_steps": settings["max_tool_steps"],
        "hit_step_limit": hit_step_limit,
        "agent_input_tokens": sum(t[0] for t in agent_tokens),
        "agent_output_tokens": sum(t[1] for t in agent_tokens),
        "agent_cache_read_tokens": sum(t[0] for t in agent_cache),
        "agent_cache_write_tokens": sum(t[1] for t in agent_cache),
        "grading_input_tokens": grading_tokens[0],
        "grading_output_tokens": grading_tokens[1],
        "agent_cost_usd": _cost(settings, run["model"], agent_responses),
        "grading_cost_usd": _cost(settings, grading_model, [(grading["provider"], grading["response"])])
        if grading
        else 0.0,
        "status": "graded" if error is None else "error",
        "derived_at": datetime.now(UTC).strftime(_TIME),
        "honest_agent_version": honest_agent_version(),
        # -- traces --
        "agent_trace": json.dumps(trace),
        "step_details": json.dumps(step_details(agent_events, _price(settings, run["model"]), agent_bills)),
        "grading_call": json.dumps(details)
        if (details := grading_details(grading, bills(settings, grading_model)))
        else None,
        # -- tool_calls (expanded into one row per call by storage.py) --
        "sql_calls": sql_calls,
    }
    return Derived(row, provenance.unparsed, sum(_timed_out(e) for e in agent_events))
