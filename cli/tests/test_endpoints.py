"""Models on OpenAI-compatible endpoints (OpenRouter, a local server), with fake clients
and recorded responses -- nothing here calls a real API."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from click.testing import CliRunner
from recorded import SETTINGS, definition, record

from honest_agent.cli import Models, endpoint_lines, main, price_sources
from honest_agent.config_file import ConfigError, load_config
from honest_agent.derive import derive_result, step_details
from honest_agent.grading import GRADING_SCHEMAS, score
from honest_agent.llm import OPENAI_CHAT, ChatCompletionsJudge, compatible_client, endpoint_body, record_format
from honest_agent.models import (
    BUILT_IN_ENDPOINTS,
    COMPATIBLE,
    OPENROUTER,
    OPENROUTER_URL,
    Endpoint,
    ModelRef,
    is_known,
    pinned,
    provider_for,
    split_endpoint,
)
from honest_agent.openai_agent_runner import OpenAIMCPAgentClient
from honest_agent.runner import run_apis, saved_endpoints, unpinned_warnings
from honest_agent.storage import connect

OPENROUTER_ENDPOINT = BUILT_IN_ENDPOINTS[OPENROUTER]
LOCAL = Endpoint("local", "http://localhost:11434/v1")


def test_an_endpoint_model_is_named_by_its_endpoint_and_split_on_the_first_colon():
    assert provider_for("openrouter:qwen/qwen3-coder") == COMPATIBLE
    assert split_endpoint("openrouter:qwen/qwen3-coder:free") == ("openrouter", "qwen/qwen3-coder:free")
    # decision: stays OpenAI's Decisions API, and a bare name is still unknown.
    assert provider_for("decision:gpt-6-luna") != COMPATIBLE
    assert is_known("local:qwen3-coder") and not is_known("qwen3-coder") and not is_known("local:")
    assert record_format("openrouter:qwen/qwen3-coder") == OPENAI_CHAT
    assert run_apis("openrouter:x/y", {"llm_judge": "claude-sonnet-5-5"}) == {
        "agent": "chat_completions",
        "llm_judge": "anthropic_messages",
    }


# -- the config file --


def _config(tmp_path: Path, text: str):
    path = tmp_path / "honest_agent_config.yml"
    path.write_text(text)
    return load_config(path)


def test_endpoints_are_read_and_openrouter_is_built_in(tmp_path: Path):
    config = _config(
        tmp_path,
        """
endpoints:
  local:
    base_url: http://localhost:11434/v1
  openrouter:
    request: {provider: {zdr: true}}
""",
    )

    assert config.endpoints["local"] == Endpoint("local", "http://localhost:11434/v1")
    openrouter = config.endpoints["openrouter"]
    assert (openrouter.base_url, openrouter.api_key_env, openrouter.kind) == (
        "https://openrouter.ai/api/v1",
        "OPENROUTER_API_KEY",
        OPENROUTER,
    )
    assert openrouter.request == {"provider": {"zdr": True}}
    assert _config(tmp_path, "model: claude-haiku-5-5\n").endpoints == BUILT_IN_ENDPOINTS


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("endpoints:\n  decision: {base_url: http://x}\n", "'decision' can't name an endpoint"),
        ("endpoints:\n  local: {api_key_env: X}\n", "needs base_url"),
        ("endpoints:\n  local: {base_url: http://x, kind: vllm}\n", "kind in endpoints.local"),
        ("model: {effort: low}\n", "needs id"),
        ("model: {id: a:b, request: [1]}\n", "request in model"),
        ("grading_model: {id: a:b, llm_judge: c:d}\n", "sets both id and llm_judge"),
    ],
)
def test_endpoint_and_long_form_mistakes_stop_at_load(tmp_path: Path, text: str, message: str):
    with pytest.raises(ConfigError, match=message):
        _config(tmp_path, text)


# -- resolving the models for a run --


@pytest.fixture
def project(tmp_path: Path, monkeypatch) -> Path:
    for var in (
        "HONEST_AGENT_MODEL",
        "HONEST_AGENT_GRADING_MODEL",
        "HONEST_AGENT_EFFORT",
        "HONEST_AGENT_GRADING_EFFORT",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "evals").mkdir()
    return tmp_path


def _run(project: Path, config: str, *args: str):
    (project / "honest_agent_config.yml").write_text(config + "targets:\n  demo: {mcp_command: x}\n")
    return CliRunner().invoke(main, ["run", *args])


def test_an_endpoint_agent_and_judge_resolve_with_their_requests_and_efforts(project, fake_run):
    result = _run(
        project,
        """
model:
  id: openrouter:qwen/qwen3-coder
  effort: medium
  request: {provider: {order: [deepinfra], allow_fallbacks: false}}
grading_model:
  extract_match: local:qwen3
  llm_judge: openrouter:anthropic/claude-sonnet-5.5
endpoints:
  local: {base_url: "http://localhost:11434/v1"}
  openrouter:
    request: {provider: {zdr: true}}
""",
    )

    assert result.exit_code == 0, result.output
    agent = fake_run["model_ref"]
    assert (agent.model_id, agent.effort) == ("qwen/qwen3-coder", "medium")
    # The model's request on top of its endpoint's.
    assert agent.request == {"provider": {"zdr": True, "order": ["deepinfra"], "allow_fallbacks": False}}
    graders = fake_run["grader_refs"]
    # The default low effort goes to OpenRouter, not to another server, which may not take one.
    assert graders["llm_judge"].effort == "low"
    assert graders["extract_match"].effort is None
    assert "WARNING" not in result.output


def test_an_effort_set_for_another_server_is_sent_with_a_warning(project, fake_run):
    result = _run(
        project,
        """
model: claude-haiku-5-5
grading_model: {id: "local:qwen3", effort: high}
endpoints:
  local: {base_url: "http://localhost:11434/v1"}
""",
    )

    assert result.exit_code == 0, result.output
    assert fake_run["grader_refs"]["llm_judge"].effort == "high"
    assert "WARNING: local:qwen3: effort high is sent as reasoning_effort, which the endpoint local may ignore." in (
        result.output
    )


@pytest.mark.parametrize(
    ("config", "args", "message"),
    [
        ("model: nowhere:qwen3\n", [], "names the endpoint 'nowhere', which isn't declared"),
        ("model: openrouter:qwen/qwen3-coder\n", [], "there's no default grading model"),
        ("model: {id: claude-haiku-5-5, request: {x: 1}}\n", [], "claude-haiku-5-5 doesn't take one"),
    ],
)
def test_endpoint_models_that_cant_run_stop_before_any_call(project, fake_run, config, args, message):
    result = _run(project, config, *args)

    assert result.exit_code != 0
    assert message in result.output
    assert not fake_run


def test_an_endpoint_key_is_checked_by_the_variable_it_names(project, fake_run, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY")

    result = _run(project, "model: openrouter:qwen/qwen3-coder\ngrading_model: claude-sonnet-5-5\n")

    assert result.exit_code != 0
    assert "OPENROUTER_API_KEY not set" in result.output
    # A local server with no api_key_env needs no key.
    result = _run(
        project,
        "model: local:qwen3\ngrading_model: claude-sonnet-5-5\nendpoints:\n  local: {base_url: 'http://localhost:1/v1'}\n",
    )
    assert result.exit_code == 0, result.output


def test_a_targets_model_replaces_the_top_level_one_whole(project, fake_run):
    (project / "honest_agent_config.yml").write_text(
        """
model:
  id: openrouter:qwen/qwen3-coder
  effort: low
  request: {provider: {order: [deepinfra], allow_fallbacks: false}}
grading_model: claude-sonnet-5-5
targets:
  demo:
    mcp_command: x
    model: {id: openrouter:qwen/qwen3-coder, effort: high}
"""
    )

    result = CliRunner().invoke(main, ["run"])

    assert result.exit_code == 0, result.output
    agent = fake_run["model_ref"]
    assert agent.effort == "high"
    assert not pinned(agent)  # the top-level pin isn't inherited


# -- the client, the judge and the agent --


def test_an_endpoint_client_takes_nothing_from_the_openai_variables(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("OPENAI_ORG_ID", "org-1")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "proj-1")
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "X-Secret: s3cret")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://proxy.example.com/v1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or")

    client = compatible_client(OPENROUTER_ENDPOINT)
    local = compatible_client(LOCAL)

    assert (client.api_key, client.organization, client.project) == ("sk-or", None, None)
    assert str(client.base_url).startswith("https://openrouter.ai/api/v1")
    headers = {k.lower(): v for k, v in client.default_headers.items() if isinstance(v, str)}
    assert "x-secret" not in headers and "openai-organization" not in headers
    assert local.api_key == "no-key"
    # Building them didn't change the environment.
    assert ("OPENAI_API_KEY", "sk-openai") in __import__("os").environ.items()


def test_openrouter_requests_require_the_parameters_and_carry_effort_its_way():
    pinned_ref = ModelRef(
        "openrouter:qwen/qwen3-coder",
        "high",
        OPENROUTER_ENDPOINT,
        {"provider": {"order": ["deepinfra"], "allow_fallbacks": False}},
    )

    assert endpoint_body(pinned_ref) == {
        "provider": {"require_parameters": True, "order": ["deepinfra"], "allow_fallbacks": False},
        "usage": {"include": True},
        "reasoning": {"effort": "high"},
    }
    assert pinned(pinned_ref)
    assert endpoint_body(ModelRef("local:qwen3", "low", LOCAL)) == {"reasoning_effort": "low"}
    assert endpoint_body(ModelRef("local:qwen3", None, LOCAL)) == {}


class _FakeCompletions:
    def __init__(self, *responses):
        self._responses = list(responses)
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(json.loads(json.dumps(kwargs)))
        return self._responses.pop(0)


def test_the_endpoint_judge_asks_for_strict_json_with_the_models_id():
    completions = _FakeCompletions({"choices": [{"message": {"content": '{"score": 1}'}}]})
    ref = ModelRef("openrouter:qwen/qwen3-coder", "low", OPENROUTER_ENDPOINT)
    judge = ChatCompletionsJudge(ref, client=NS(chat=NS(completions=completions)))
    schema = GRADING_SCHEMAS["llm_judge"]

    asyncio.run(judge.complete("grade", model=ref.name, max_tokens=200, schema=schema, effort="low"))

    (call,) = completions.calls
    assert call["model"] == "qwen/qwen3-coder"
    assert call["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "grade", "strict": True, "schema": schema},
    }
    assert call["extra_body"]["provider"] == {"require_parameters": True}
    assert call["extra_body"]["reasoning"] == {"effort": "low"}


class _FakeMCP:
    def __init__(self):
        self.calls = []

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return NS(content=[NS(type="text", text="2297")], isError=False)


def _completion(content=None, tool_calls=None):
    return NS(choices=[NS(message=NS(content=content, tool_calls=tool_calls))])


class _Recorder:
    def __init__(self):
        self.calls: list[tuple] = []

    async def call(self, kind, provider, request, pending):
        response = await pending
        self.calls.append((kind, provider, request, response))
        return response


def test_broken_tool_arguments_go_back_as_a_failed_tool_call_and_the_loop_goes_on():
    broken = NS(id="call_1", function=NS(name="execute_query", arguments='{"sql": "select 1'))
    completions = _FakeCompletions(_completion(None, [broken]), _completion("2297"))
    mcp, recorder = _FakeMCP(), _Recorder()
    tool = NS(name="execute_query", description="Run SQL", input_schema={"type": "object"})
    agent = OpenAIMCPAgentClient(
        mcp, model="qwen/qwen3-coder", tools=[tool], client=NS(chat=NS(completions=completions)), extra_body={}
    )

    asyncio.run(agent.run("How many?", recorder))

    assert mcp.calls == []  # the server never saw the broken call
    _, _, request, result = recorder.calls[1]
    assert request["arguments"] == {"invalid_json": '{"sql": "select 1'}
    assert result.isError and "weren't valid JSON" in result.content[0].text
    assert completions.calls[1]["messages"][-1]["role"] == "tool"
    assert len(completions.calls) == 2


# -- what a run records and derives --


def _chat(content=None, tool_calls=None, cost=None, host=None, model="qwen/qwen3-coder"):
    usage = {"prompt_tokens": 100, "completion_tokens": 10}
    if cost is not None:
        usage["cost"] = cost
    response = {"model": model, "choices": [{"message": {"content": content, "tool_calls": tool_calls}}]}
    return response | {"usage": usage} | ({"provider": host} if host else {})


def test_billed_cost_and_the_serving_host_come_from_the_response(tmp_path: Path):
    path = str(tmp_path / "results.duckdb")
    broken_call = {"id": "c1", "type": "function", "function": {"name": "execute_query", "arguments": "{oops"}}
    record(
        path,
        [
            ("model_call", OPENAI_CHAT, {"model": "qwen/qwen3-coder"}, _chat(None, [broken_call], 0.0004, "DeepInfra")),
            (
                "tool_call",
                "mcp",
                {"tool_use_id": "c1", "name": "execute_query", "arguments": {"invalid_json": "{oops"}},
                {"content": [{"type": "text", "text": "The arguments weren't valid JSON: {oops"}], "isError": True},
            ),
            ("model_call", OPENAI_CHAT, {"model": "qwen/qwen3-coder"}, _chat("2297", cost=0.0002, host="Together")),
        ],
        eval_definition=definition(grading_method="contains", expected_answer="2297"),
        model="openrouter:qwen/qwen3-coder",
        settings=SETTINGS | saved_endpoints(ModelRef("openrouter:qwen/qwen3-coder", None, OPENROUTER_ENDPOINT), {}),
    )
    con = connect(path)
    try:
        row = derive_result(con, "r1").row  # broken arguments don't break deriving (or rebuild)
    finally:
        con.close()

    assert row["agent_cost_usd"] == pytest.approx(0.0006)  # billed, with no price saved
    steps = json.loads(row["step_details"])["steps"]
    assert [(s["served_by"], s["cost_usd"], s["billed"]) for s in steps] == [
        ("DeepInfra", 0.0004, True),
        ("Together", 0.0002, True),
    ]
    trace = json.loads(row["agent_trace"])
    blocks = [b for m in trace if isinstance(m["content"], list) for b in m["content"]]
    assert {"type": "tool_use", "id": "c1", "name": "execute_query", "input": {"invalid_json": "{oops"}} in blocks


def test_only_openrouter_costs_are_billed(tmp_path: Path):
    """Another server's usage.cost isn't trusted: its calls are priced from prices:, or unpriced."""
    path = str(tmp_path / "results.duckdb")
    record(
        path,
        [("model_call", OPENAI_CHAT, {"model": "qwen3"}, _chat("2297", cost=0.5))],
        eval_definition=definition(grading_method="contains", expected_answer="2297"),
        model="local:qwen3",
        settings=SETTINGS | saved_endpoints(ModelRef("local:qwen3", None, LOCAL), {}),
    )
    con = connect(path)
    try:
        row = derive_result(con, "r1").row
    finally:
        con.close()

    assert row["agent_cost_usd"] is None
    assert json.loads(row["step_details"])["steps"][0]["billed"] is False


def test_an_unpriced_endpoint_call_without_a_billed_cost_has_no_cost():
    events = [{"kind": "model_call", "provider": OPENAI_CHAT, "response": _chat("x"), "duration_ms": 1}]

    assert step_details(events)["steps"][0]["cost_usd"] is None


def test_an_unpinned_openrouter_model_gets_a_warning_naming_its_hosts(tmp_path: Path):
    path = str(tmp_path / "results.duckdb")
    agent = ModelRef("openrouter:qwen/qwen3-coder", None, OPENROUTER_ENDPOINT)
    judge = ModelRef(
        "openrouter:anthropic/claude-sonnet-5.5",
        "low",
        OPENROUTER_ENDPOINT,
        {"provider": {"order": ["anthropic"], "allow_fallbacks": False}},
    )
    call = ("model_call", OPENAI_CHAT, {"model": "qwen/qwen3-coder"})
    record(
        path,
        [
            (*call, _chat("a", host="DeepInfra")),
            (*call, _chat("b", host="DeepInfra")),
            (*call, _chat("c", host="Together", model="qwen/qwen3-coder-fallback")),
            ("grading_call", OPENAI_CHAT, {"model": judge.name}, _chat('{"score": 1}', host="Anthropic")),
        ],
        eval_definition=definition(grading_method="llm_judge"),
    )
    con = connect(path)
    try:
        warnings = unpinned_warnings(con, "run_1", agent, {"llm_judge": judge})
    finally:
        con.close()

    assert warnings == [
        "openrouter:qwen/qwen3-coder wasn't pinned to a host. OpenRouter served it from DeepInfra (2 calls) and "
        "Together (1 call). Some calls were answered by qwen/qwen3-coder-fallback instead."
    ]


def test_a_pinned_agent_isnt_warned_about_for_an_unpinned_judge_of_the_same_name(tmp_path: Path):
    path = str(tmp_path / "results.duckdb")
    pin = {"provider": {"order": ["deepinfra"], "allow_fallbacks": False}}
    agent = ModelRef("openrouter:qwen/qwen3-coder", None, OPENROUTER_ENDPOINT, pin)
    judge = ModelRef("openrouter:qwen/qwen3-coder", "low", OPENROUTER_ENDPOINT)
    record(
        path,
        [
            ("model_call", OPENAI_CHAT, {"model": "qwen/qwen3-coder"}, _chat("a", host="DeepInfra")),
            ("grading_call", OPENAI_CHAT, {"model": judge.name}, _chat('{"score": 1}', host="Together")),
        ],
        eval_definition=definition(grading_method="llm_judge"),
    )
    con = connect(path)
    try:
        warnings = unpinned_warnings(con, "run_1", agent, {"llm_judge": judge})
    finally:
        con.close()

    assert warnings == [
        "openrouter:qwen/qwen3-coder wasn't pinned to a host. OpenRouter served it from Together (1 call)."
    ]


def test_each_roles_request_is_saved_even_when_the_agent_and_a_judge_share_a_name():
    pin = {"provider": {"order": ["deepinfra"], "allow_fallbacks": False}}
    agent = ModelRef("openrouter:qwen/qwen3-coder", None, OPENROUTER_ENDPOINT, pin)
    judge = ModelRef("openrouter:qwen/qwen3-coder", "low", OPENROUTER_ENDPOINT)

    requests = saved_endpoints(agent, {"extract_match": judge, "llm_judge": judge})["requests"]

    assert requests["agent"]["provider"]["order"] == ["deepinfra"] and "reasoning" not in requests["agent"]
    assert "order" not in requests["llm_judge"]["provider"] and requests["llm_judge"]["reasoning"] == {"effort": "low"}


def test_debug_shows_an_endpoints_request_as_written(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    zdr = Endpoint(
        OPENROUTER,
        OPENROUTER_URL,
        "OPENROUTER_API_KEY",
        {"provider": {"zdr": True, "data_collection": "deny"}},
        OPENROUTER,
    )
    agent = ModelRef("openrouter:qwen/qwen3-coder", None, zdr)
    models = Models(agent, {"llm_judge": ModelRef("local:qwen3", None, LOCAL)}, False, False)

    assert endpoint_lines(models) == [
        (
            "openrouter at https://openrouter.ai/api/v1, OPENROUTER_API_KEY set; "
            "request: {provider: {zdr: true, data_collection: deny}}",
            None,
        ),
        ("local at http://localhost:11434/v1, no key", None),
    ]


def test_debug_names_openrouters_billed_cost_even_with_a_prices_entry(tmp_path: Path):
    config = _config(
        tmp_path,
        'model: openrouter:qwen/qwen3-coder\nprices:\n  "openrouter:qwen/qwen3-coder": {input: 1, output: 2}\n',
    )
    models = Models(ModelRef("openrouter:qwen/qwen3-coder", None, OPENROUTER_ENDPOINT), {}, False, False)

    assert price_sources(models, config) == "openrouter:qwen/qwen3-coder billed by openrouter per call"


# -- reading a judge's reply --


@pytest.mark.parametrize(
    "reply",
    [
        '{"score": 1.0, "rationale": "ok"}',
        '<think>The answer {maybe} matches.</think>\n{"score": 1.0, "rationale": "ok"}',
        'Here it is:\n```json\n{"score": 1.0, "rationale": "ok"}\n```',
    ],
)
def test_a_judges_json_is_found_around_thinking_and_fences(reply: str):
    assert score("llm_judge", "2297", "2297", reply).score == 1.0


class _RejectingJudge:
    async def complete(self, prompt, model, max_tokens, schema, effort=None):
        import httpx2 as httpx
        import openai

        request = httpx.Request("POST", "https://localhost:11434/v1/chat/completions")
        raise openai.BadRequestError(
            "Error code: 400",
            response=httpx.Response(400, request=request),
            body={"message": "response_format json_schema is not supported"},
        )


class _AnswersAtOnce:
    async def run(self, prompt, record):
        await record.call("model_call", OPENAI_CHAT, {"model": "qwen3"}, _returns(_chat("2297")))


async def _returns(value):
    return value


def test_an_endpoint_that_rejects_the_grading_request_stops_the_run(tmp_path: Path):
    from honest_agent.raw import RunRecorder
    from honest_agent.runner import GradingRejected, eval_loop
    from honest_agent.storage import read_all_results

    path = str(tmp_path / "results.duckdb")
    judge = ModelRef("local:qwen3", None, LOCAL)
    evals = [definition(eval_id=f"e{i}", grading_method="llm_judge") for i in range(3)]
    con = connect(path)
    try:
        recorder = RunRecorder(con)
        recorder.start_run(
            "run_1",
            agent_name="demo",
            target="demo",
            model="local:qwen3",
            judge_model=judge.name,
            settings={"max_tool_steps": 5, "mcp": {}, "ignore_tools": []},
            tools_offered=[],
        )
        with pytest.raises(GradingRejected, match="local:qwen3 can't grade: localhost:11434 rejected a model call"):
            asyncio.run(
                eval_loop(
                    _AnswersAtOnce(),
                    evals,
                    {"llm_judge": judge},
                    {judge.name: _RejectingJudge()},
                    "run_1",
                    recorder,
                    con,
                )
            )
    finally:
        con.close()

    # The first eval is stored as errored, and no other eval ran.
    assert [(r["eval_id"], r["status"]) for r in read_all_results(path)] == [("e0", "error")]
