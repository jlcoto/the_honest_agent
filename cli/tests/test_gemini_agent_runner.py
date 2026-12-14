"""The Gemini agent loop, with a fake Interactions client and MCP server built from Google's
own SDK types (no API key or network needed), and how its recorded calls read back."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from click.testing import CliRunner
from google.genai._gaos.types import interactions as t

from honest_agent.agent_runner import to_jsonable
from honest_agent.cli import main
from honest_agent.derive import _assistant_content, _thinking_tokens, _wants_tools, cut_off
from honest_agent.gemini_agent_runner import GeminiAgentClient, InteractionStopped
from honest_agent.llm import (
    GEMINI_INTERACTIONS,
    GeminiJudge,
    effort_params,
    make_judge,
    record_format,
    response_cache_tokens,
    response_stop,
    response_text,
    response_tokens,
)
from honest_agent.models import GEMINI, GOOGLE, ModelRef, looks_less_capable, provider_for
from honest_agent.prices import call_cost, price_for
from honest_agent.runner import run_apis


class _FakeInteractions:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(json.loads(json.dumps(kwargs)))
        return self._responses.pop(0)


class _FakeMCP:
    def __init__(self, is_error=False):
        self.calls = []
        self._is_error = is_error

    async def list_tools(self):
        tool = NS(name="execute_query", description="Run SQL", input_schema={"type": "object", "properties": {}})
        return NS(tools=[tool])

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return NS(content=[NS(type="text", text="order_count\n2297")], is_error=self._is_error)


class _Recorder:
    """Stands in for raw.EvalRecorder: keeps what each call was recorded with."""

    def __init__(self):
        self.calls: list[tuple] = []

    async def call(self, kind, provider, request, pending):
        self.calls.append((kind, provider, json.loads(json.dumps(request))))
        return await pending


def _call(call_id: str, sql: str) -> t.FunctionCallStep:
    return t.FunctionCallStep(type="function_call", id=call_id, name="execute_query", arguments={"sql": sql})


def _thought(signature: str) -> t.ThoughtStep:
    return t.ThoughtStep(type="thought", signature=signature)


def _output(words: str) -> t.ModelOutputStep:
    return t.ModelOutputStep(type="model_output", content=[t.TextContent(type="text", text=words)])


def _interaction(*steps, status="completed", **fields) -> t.Interaction:
    return t.Interaction(status=status, steps=list(steps), **fields)


def _run(*responses, mcp=None, **options) -> tuple[_Recorder, _FakeMCP, _FakeInteractions]:
    gemini = _FakeInteractions(responses)
    mcp, recorder = mcp or _FakeMCP(), _Recorder()
    tools = asyncio.run(mcp.list_tools()).tools
    agent = GeminiAgentClient(mcp, model="gemini-3.8-flash", tools=tools, client=NS(interactions=gemini), **options)
    asyncio.run(agent.run("How many?", recorder))
    return recorder, mcp, gemini


def test_gemini_models_route_to_gemini_and_decision_models_stay_decision_models():
    assert provider_for("gemini-3.8-flash") == GEMINI
    assert provider_for("Gemini-4-Hydrogen") == GEMINI
    assert provider_for("gemini-decision-1") == GOOGLE


def test_gemini_agent_records_each_call_and_sends_tool_results_back():
    sql = "select count(*) from orders where year(o_orderdate) = 1996"

    recorder, mcp, gemini = _run(
        _interaction(_call("c1", sql), status="requires_action"), _interaction(_output("2297"))
    )

    assert [(kind, provider) for kind, provider, _ in recorder.calls] == [
        ("model_call", "gemini"),
        ("tool_call", "mcp"),
        ("model_call", "gemini"),
    ]
    assert mcp.calls == [("execute_query", {"sql": sql})]
    assert recorder.calls[1][2] == {"tool_use_id": "c1", "name": "execute_query", "arguments": {"sql": sql}}
    first, second = gemini.calls
    assert first["input"] == [{"type": "user_input", "content": [{"type": "text", "text": "How many?"}]}]
    assert first["store"] is False
    assert first["model"] == "gemini-3.8-flash"
    assert second["input"][-1] == {
        "type": "function_result",
        "call_id": "c1",
        "name": "execute_query",
        "result": "order_count\n2297",
        "is_error": False,
    }
    # The record keeps only the new step, since earlier events hold the rest.
    assert recorder.calls[2][2]["input"] == [second["input"][-1]]
    assert recorder.calls[2][2]["tools"] == ["execute_query"]


def test_gemini_gets_only_function_tools_never_an_mcp_server_or_agent():
    # The loop stays here, through sql_guard, tool_timeout and the record: a request that
    # let Google reach the MCP server itself (mcp_server), or run as an agent or in an
    # environment, would skip all three.
    recorder, _, gemini = _run(_interaction(_call("c1", "select 1")), _interaction(_output("1")))

    for call in gemini.calls:
        assert {tool["type"] for tool in call["tools"]} == {"function"}
        assert not {"agent", "environment", "environment_id", "agent_config"} & set(call)
    assert gemini.calls[0]["tools"] == [
        {
            "type": "function",
            "name": "execute_query",
            "description": "Run SQL",
            "parameters": {"type": "object", "properties": {}},
        }
    ]


def test_gemini_agent_passes_thoughts_back_unchanged_and_in_order():
    _, _, gemini = _run(
        _interaction(_thought("c2lnLTE="), _call("c1", "select 1"), _thought("c2lnLTI=")),
        _interaction(_thought("c2lnLTM="), _output("1")),
    )

    sent = gemini.calls[1]["input"]
    assert [step["type"] for step in sent] == ["user_input", "thought", "function_call", "thought", "function_result"]
    assert sent[1] == {"type": "thought", "signature": "c2lnLTE="}
    assert sent[3] == {"type": "thought", "signature": "c2lnLTI="}


def test_gemini_agent_runs_parallel_calls_in_order_and_answers_each():
    _, mcp, gemini = _run(
        _interaction(_call("c_a", "select 1"), _call("c_b", "select 2")), _interaction(_output("1 and 2"))
    )

    assert mcp.calls == [("execute_query", {"sql": "select 1"}), ("execute_query", {"sql": "select 2"})]
    sent = gemini.calls[1]["input"]
    assert [(step["type"], step.get("id") or step.get("call_id")) for step in sent[1:]] == [
        ("function_call", "c_a"),
        ("function_call", "c_b"),
        ("function_result", "c_a"),
        ("function_result", "c_b"),
    ]


def test_a_failed_tool_call_goes_back_as_an_error():
    _, _, gemini = _run(_interaction(_call("c1", "select 1")), _interaction(_output("sorry")), mcp=_FakeMCP(True))

    assert gemini.calls[1]["input"][-1]["is_error"] is True


def test_gemini_agent_sends_effort_as_thinking_level_only_when_set():
    recorder, _, gemini = _run(_interaction(_output("2297")), effort="low")
    assert gemini.calls[0]["generation_config"] == {"thinking_level": "low"}
    assert recorder.calls[0][2]["effort"] == "low"

    recorder, _, gemini = _run(_interaction(_output("2297")))
    assert "generation_config" not in gemini.calls[0]  # the model's own default
    assert "effort" not in recorder.calls[0][2]
    assert effort_params(GEMINI_INTERACTIONS, None) == {}


def test_gemini_agent_sends_server_instructions_as_the_system_instruction():
    recorder, _, gemini = _run(_interaction(_output("2297")), instructions="Use DuckDB SQL.")

    assert gemini.calls[0]["system_instruction"] == "Use DuckDB SQL."
    assert recorder.calls[0][2]["system"] == "server instructions"


def test_gemini_agent_stops_at_an_incomplete_reply_even_with_a_tool_call():
    recorder, mcp, _ = _run(_interaction(_call("c1", "sel"), status="incomplete"))

    assert [kind for kind, _, _ in recorder.calls] == ["model_call"]
    assert mcp.calls == []


def test_gemini_agent_stops_at_max_tool_steps():
    recorder, _, _ = _run(_interaction(_call("c1", "select 1")), max_tool_steps=1)

    assert [kind for kind, _, _ in recorder.calls] == ["model_call", "tool_call"]


def test_a_paused_reply_stops_the_eval_with_a_clear_error():
    with pytest.raises(InteractionStopped, match="Gemini paused its reply \\(status requires_continuation\\)"):
        _run(_interaction(_output("Part one"), status="requires_continuation", continuation_token="tok"))


def test_a_failed_interaction_stops_the_eval_with_googles_reason():
    failed = _interaction(status="failed", errors=[t.Error(message="Internal error")])
    with pytest.raises(InteractionStopped, match="ended with status failed: Internal error"):
        _run(failed)


def test_googles_interactions_error_reads_as_one_line():
    import httpx2 as httpx
    from google.genai import _interactions_errors as errors

    from honest_agent.llm import provider_error

    request = httpx.Request("POST", "https://generativelanguage.googleapis.com/v1beta/interactions")
    body = [{"error": {"code": 400, "message": "API key not valid. Please pass a valid API key.", "status": "x"}}]
    rejected = errors.BadRequestError(
        "Error code: 400 - [...]", response=httpx.Response(400, request=request), body=body
    )

    assert provider_error(rejected) == (
        "Google rejected a model call (HTTP 400): API key not valid. Please pass a valid API key."
    )


def _recorded(*steps, status="completed", **fields) -> dict:
    return to_jsonable(_interaction(*steps, status=status, **fields))


def test_a_recorded_gemini_reply_reads_like_the_others():
    answered = _recorded(_thought("c2ln"), _output("It was "), _output("2297."))
    assert response_text(GEMINI_INTERACTIONS, answered) == "It was 2297."
    assert response_stop(GEMINI_INTERACTIONS, answered) == "end_turn"
    assert not _wants_tools({"provider": GEMINI, "response": answered})

    asked = _recorded(_thought("c2ln"), _call("c1", "select 1"), status="requires_action")
    assert response_text(GEMINI_INTERACTIONS, asked) == ""
    assert response_stop(GEMINI_INTERACTIONS, asked) == "tool_use"
    assert _wants_tools({"provider": GEMINI, "response": asked})
    assert _assistant_content({"provider": GEMINI, "response": asked}) == [
        {"type": "tool_use", "id": "c1", "name": "execute_query", "input": {"sql": "select 1"}}
    ]

    # Cut off at the token limit: that wins over the tool call in it, and reads as one.
    cut = _recorded(_call("c1", "sel"), status="incomplete")
    assert response_stop(GEMINI_INTERACTIONS, cut) == "max_tokens"
    assert cut_off({"provider": GEMINI, "response": cut})


def test_gemini_thinking_counts_as_output_and_cached_tokens_are_priced_as_reads():
    usage = t.Usage(
        total_input_tokens=10_000, total_output_tokens=200, total_thought_tokens=800, total_cached_tokens=4_000
    )
    response = _recorded(_output("2297"), usage=usage)

    assert response_tokens(GEMINI_INTERACTIONS, response) == (10_000, 1_000)
    assert response_cache_tokens(GEMINI_INTERACTIONS, response) == (4_000, 0)
    assert _thinking_tokens(GEMINI, response) == 800
    price, source = price_for("gemini-3.8-flash")
    assert source == "built-in"
    # 6,000 uncached input at $0.75, 4,000 cached at $0.075, 1,000 output at $3.75 per million.
    assert call_cost(price, GEMINI_INTERACTIONS, response) == pytest.approx(
        (6_000 * 0.75 + 4_000 * 0.075 + 1_000 * 3.75) / 1e6
    )


def _invoke_run(args, **env):
    Path("evals").mkdir()
    keys = {"ANTHROPIC_API_KEY": "", "OPENAI_API_KEY": "", "GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""}
    return CliRunner().invoke(
        main,
        ["run", "--evals-dir", "evals", "--mcp-command", "python server.py", *args],
        env={**keys, "HONEST_AGENT_MODEL": "", "HONEST_AGENT_GRADING_MODEL": "", **env},
    )


def test_a_gemini_agent_runs_with_a_grading_model_from_another_provider(fake_run, in_tmp_dir):
    result = _invoke_run(
        ["--model", "gemini-3.8-flash", "--grading-model", "claude-sonnet-5-5"],
        GEMINI_API_KEY="test",
        ANTHROPIC_API_KEY="test",
    )

    assert result.exit_code == 0, result.output
    assert fake_run["model"] == "gemini-3.8-flash"
    assert run_apis("gemini-3.8-flash", {"extract_match": "claude-sonnet-5-5"}) == {
        "agent": "gemini_interactions",
        "extract_match": "anthropic_messages",
    }


def test_a_gemini_agent_reads_googles_other_key_too(fake_run, in_tmp_dir):
    result = _invoke_run(
        ["--model", "gemini-3.8-flash", "--grading-model", "claude-sonnet-5-5"],
        GOOGLE_API_KEY="test",
        ANTHROPIC_API_KEY="test",
    )

    assert result.exit_code == 0, result.output


def test_a_google_key_alone_runs_gemini_flash_graded_by_gemini_4_hydrogen(fake_run, in_tmp_dir):
    result = _invoke_run([], GEMINI_API_KEY="test")

    assert result.exit_code == 0, result.output
    assert fake_run["model"] == "gemini-3.8-flash"
    assert fake_run["graders"] == {"extract_match": "gemini-4-hydrogen", "llm_judge": "gemini-4-hydrogen"}
    assert "No --model given; using gemini-3.8-flash (GEMINI_API_KEY (or GOOGLE_API_KEY) is set)." in result.output
    assert "the default for Google agents" in result.output
    # Hydrogen ranks above Flash, so the default pair gets no "less capable" warning.
    assert "WARNING" not in result.output


def test_googles_other_key_alone_picks_the_defaults_too(fake_run, in_tmp_dir):
    result = _invoke_run([], GOOGLE_API_KEY="test")

    assert result.exit_code == 0, result.output
    assert fake_run["model"] == "gemini-3.8-flash"


def test_a_google_key_with_another_providers_key_and_no_model_stops_the_run(fake_run, in_tmp_dir):
    result = _invoke_run([], GEMINI_API_KEY="test", OPENAI_API_KEY="test")

    assert result.exit_code == 1
    assert "OPENAI_API_KEY and GEMINI_API_KEY (or GOOGLE_API_KEY) are both set" in result.output
    assert not fake_run


def test_a_gemini_model_can_grade_another_providers_agent(fake_run, in_tmp_dir):
    result = _invoke_run(
        ["--model", "claude-haiku-5-5", "--grading-model", "gemini-4-hydrogen"],
        ANTHROPIC_API_KEY="test",
        GEMINI_API_KEY="test",
    )

    assert result.exit_code == 0, result.output
    assert fake_run["graders"]["llm_judge"] == "gemini-4-hydrogen"


def test_a_less_capable_gemini_judge_gets_the_warning():
    assert looks_less_capable("gemini-3.8-flash", "gemini-4-carbon")
    assert looks_less_capable("gemini-4-hydrogen", "gemini-4-neon")
    assert not looks_less_capable("gemini-4-hydrogen", "gemini-3.8-flash")
    assert looks_less_capable("gemini-3.1-flash-lite", "gemini-3.8-flash")


def test_the_gemini_judge_asks_for_json_matching_the_schema_and_stores_nothing(monkeypatch):
    reply = _interaction(_output('{"score": 1.0, "reason": "Right."}'))
    gemini = _FakeInteractions([reply])
    schema = {"type": "object", "properties": {"score": {"type": "number"}}, "required": ["score"]}

    response = asyncio.run(
        GeminiJudge(NS(interactions=gemini)).complete(
            "Grade this.", model="gemini-4-hydrogen", max_tokens=1024, schema=schema, effort="low"
        )
    )

    (call,) = gemini.calls
    assert call == {
        "model": "gemini-4-hydrogen",
        "input": "Grade this.",
        "response_format": {"type": "text", "mime_type": "application/json", "schema": schema},
        "store": False,
        "generation_config": {"thinking_level": "low"},
    }
    recorded = to_jsonable(response)
    assert json.loads(response_text(GEMINI_INTERACTIONS, recorded)) == {"score": 1.0, "reason": "Right."}
    monkeypatch.setenv("GEMINI_API_KEY", "test")  # the client is built, never called
    assert isinstance(make_judge(ModelRef("gemini-4-hydrogen")), GeminiJudge)
    assert record_format("gemini-4-hydrogen") == GEMINI_INTERACTIONS


def test_a_gemini_agent_without_its_key_names_it(fake_run, in_tmp_dir):
    result = _invoke_run(
        ["--model", "gemini-3.8-flash", "--grading-model", "claude-sonnet-5-5"], ANTHROPIC_API_KEY="test"
    )

    assert result.exit_code == 1
    assert "GEMINI_API_KEY (or GOOGLE_API_KEY) not set" in result.output
