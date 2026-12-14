"""The model providers honest-agent can use, for both the agent under test and the
grader: Anthropic (Claude), OpenAI (GPT), Google (Gemini) or a model behind an
OpenAI-compatible endpoint (OpenRouter, a local server), and for llm_judge evals also a
decision model (TypeSafe's Jev, OpenAI's Decisions API, Google's
Gemini Decisions). The provider is inferred from the model name (models.py), so a run
only needs the API key for the providers its models come from.

Each call is recorded in its API's response format (the record formats below), and the
readers here and in derive.py branch on that format, never on the provider.

Imports of the providers' SDKs stay inside constructors, so none is needed unless a
model from that provider is actually used.
"""

from __future__ import annotations

import json
from typing import Any, Protocol

from .models import (
    ANTHROPIC,
    COMPATIBLE,
    GEMINI,
    GOOGLE,
    OPENAI,
    OPENAI_DECISIONS,
    OPENAI_DECISIONS_PREFIX,
    TYPESAFE,
    Endpoint,
    ModelRef,
    merged,
    provider_for,
)

# Record formats: what raw.events records a call under (its `provider` column), one per
# API, since each API shapes its responses its own way. A provider with two APIs has two:
# OpenAI's Chat Completions came first, so its records kept the provider's name; honest-agent
# no longer sends OpenAI's own models there, but its stored runs still read, and
# OpenAI-compatible endpoints speak it. The values are stored, so they never change.
ANTHROPIC_MESSAGES = "anthropic"
OPENAI_CHAT = "openai"
OPENAI_RESPONSES = "openai_responses"
GEMINI_INTERACTIONS = "gemini"
TYPESAFE_DECISIONS = "typesafe"
OPENAI_DECISIONS_API = "openai_decisions"
GOOGLE_DECISIONS = "google"
DECISION_FORMATS = (TYPESAFE_DECISIONS, OPENAI_DECISIONS_API, GOOGLE_DECISIONS)
# A tool call to the MCP server, recorded as the server returned it.
MCP_TOOL = "mcp"

# The format a provider's calls are recorded in: OpenAI's models go to the Responses API.
_FORMATS = {
    ANTHROPIC: ANTHROPIC_MESSAGES,
    OPENAI: OPENAI_RESPONSES,
    GEMINI: GEMINI_INTERACTIONS,
    COMPATIBLE: OPENAI_CHAT,
    TYPESAFE: TYPESAFE_DECISIONS,
    OPENAI_DECISIONS: OPENAI_DECISIONS_API,
    GOOGLE: GOOGLE_DECISIONS,
}


class UnknownFormat(ValueError):
    """A record format no reader knows: a record from a newer honest-agent, or a bug."""

    def __init__(self, fmt: str):
        super().__init__(f"honest-agent can't read calls recorded as {fmt!r}.")


def effort_params(fmt: str, effort: str | None) -> dict:
    """The request parameters that set `effort` on the API of record format `fmt`; none
    when it's unset, so the provider's default applies."""
    if effort is None:
        return {}
    if fmt == ANTHROPIC_MESSAGES:
        return {"output_config": {"effort": effort}}
    if fmt == OPENAI_RESPONSES:
        return {"reasoning": {"effort": effort}}
    if fmt == OPENAI_CHAT:
        return {"reasoning_effort": effort}
    if fmt == GEMINI_INTERACTIONS:
        return {"generation_config": {"thinking_level": effort}}
    raise UnknownFormat(fmt)


class Judge(Protocol):
    """A single prompt-in call, which is all grading needs, with the reply constrained to
    `schema` (a JSON schema). Returns the provider's response object as-is: the run
    records it raw, and derive.py reads the reply's text back."""

    async def complete(
        self, prompt: str, model: str, max_tokens: int, schema: dict, effort: str | None = None
    ) -> Any: ...


class AnthropicJudge:
    def __init__(self, client: Any = None):
        if client is None:
            import anthropic

            client = anthropic.AsyncAnthropic()
        self._client = client

    async def complete(self, prompt: str, model: str, max_tokens: int, schema: dict, effort: str | None = None) -> Any:
        # Structured output: the reply is a text block holding JSON that matches `schema`.
        # Thinking counts toward max_tokens, so a low effort also keeps the verdict in it.
        output_config: dict = {"format": {"type": "json_schema", "schema": schema}}
        if effort is not None:
            output_config["effort"] = effort
        return await self._client.messages.create(
            model=model,
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": prompt}],
            output_config=output_config,
        )


class OpenAIJudge:
    """GPT as the judge, on the Responses API like the OpenAI agent; its calls are
    recorded as OPENAI_RESPONSES (record_format)."""

    def __init__(self, client: Any = None):
        self._client = client or openai_client()

    async def complete(self, prompt: str, model: str, max_tokens: int, schema: dict, effort: str | None = None) -> Any:
        # Structured output: the reply's text is JSON that matches `schema`.
        # No output cap here: on reasoning models (gpt-5.x, o-series) the cap also
        # counts hidden reasoning tokens, so a small one can leave the answer empty.
        # Grading prompts ask for a one-line JSON object, so the output stays short.
        # Nothing is kept at OpenAI (`store: false`), as for the agent.
        return await self._client.responses.create(
            model=model,
            input=[{"role": "user", "content": prompt}],
            text={"format": {"type": "json_schema", "name": "grade", "strict": True, "schema": schema}},
            store=False,
            **effort_params(OPENAI_RESPONSES, effort),
        )


def endpoint_body(ref: ModelRef) -> dict:
    """What a call to a model on an endpoint adds to the request body (sent as the SDK's
    `extra_body`): the endpoint's and the model's `request`, and the effort. OpenRouter
    takes effort as `reasoning: {effort}`, always gets `require_parameters` (so a host that
    would ignore the tools or the JSON schema isn't picked) and reports the billed cost;
    any other server gets `reasoning_effort`, which it may ignore (runner warns)."""
    body = ref.request
    if ref.endpoint is not None and ref.endpoint.reports_cost:
        body = merged({"provider": {"require_parameters": True}, "usage": {"include": True}}, body)
        if ref.effort:
            body = merged(body, {"reasoning": {"effort": ref.effort}})
    elif ref.effort:
        body = merged(body, effort_params(OPENAI_CHAT, ref.effort))
    return body


class ChatCompletionsJudge:
    """A model on an OpenAI-compatible endpoint as the judge, on Chat Completions like
    its agent; its calls are recorded as OPENAI_CHAT (record_format). The reply must
    follow the schema strictly: an endpoint that rejects `response_format` fails the
    call, and the run stops (runner)."""

    def __init__(self, ref: ModelRef, client: Any = None):
        self._ref = ref
        self._client = client or compatible_client(ref.endpoint)

    async def complete(self, prompt: str, model: str, max_tokens: int, schema: dict, effort: str | None = None) -> Any:
        # No output cap, as for OpenAI: reasoning models count thinking in it. The effort
        # is the ref's, in the shape its endpoint takes (endpoint_body).
        return await self._client.chat.completions.create(
            model=self._ref.model_id,
            messages=[{"role": "user", "content": prompt}],
            response_format={"type": "json_schema", "json_schema": {"name": "grade", "strict": True, "schema": schema}},
            extra_body=endpoint_body(self._ref),
        )


class GeminiJudge:
    """Gemini as the judge, on the Interactions API like the Gemini agent; its calls are
    recorded as GEMINI_INTERACTIONS (record_format)."""

    def __init__(self, client: Any = None):
        self._client = client or gemini_client()

    async def complete(self, prompt: str, model: str, max_tokens: int, schema: dict, effort: str | None = None) -> Any:
        # Structured output: the reply's text is JSON that matches `schema`. No output cap,
        # as for OpenAI: Gemini's counts thought tokens, so a small one can leave the
        # answer empty. Nothing is kept at Google (`store: false`), as for the agent.
        return await self._client.interactions.create(
            model=model,
            input=prompt,
            response_format={"type": "text", "mime_type": "application/json", "schema": schema},
            store=False,
            **effort_params(GEMINI_INTERACTIONS, effort),
        )


# The one question a decision model answers, under this name, about the llm_judge
# prompt's question, expected answer and given answer (grading.judge_state).
DECISION_QUESTION_NAME = "correct"


class DecisionJudge(Protocol):
    """A yes/no question about `state`, answered with a probability. Returns the
    provider's response object as-is, like Judge: the run records it raw, and derive.py
    reads the probability back (decision_answer)."""

    async def decide(self, state: str, question: str, model: str) -> Any: ...


class TypeSafeDecisionJudge:
    def __init__(self, client: Any = None):
        if client is None:
            import typesafe_sdk

            client = typesafe_sdk.AsyncTypeSafeClient()  # reads TYPESAFE_API_KEY
        self._client = client

    async def decide(self, state: str, question: str, model: str) -> Any:
        return await self._client.system_one(
            state=state,
            questions={DECISION_QUESTION_NAME: {"type": "noul", "instructions": question}},
            model=model,
        )


class OpenAIDecisionJudge:
    def __init__(self, client: Any = None):
        self._client = client or openai_client()

    async def decide(self, state: str, question: str, model: str) -> Any:
        return await self._client.decisions.create(
            model=model.removeprefix(OPENAI_DECISIONS_PREFIX),
            input=state,
            questions=[{"type": "predicate", "name": DECISION_QUESTION_NAME, "instructions": question}],
        )


class GeminiDecisionJudge:
    def __init__(self, client: Any = None):
        self._client = client or gemini_client()

    async def decide(self, state: str, question: str, model: str) -> Any:
        return await self._client.decisions.create(
            model=model if model.startswith("models/") else f"models/{model}",
            input=state,
            questions={DECISION_QUESTION_NAME: {"type": "noul", "instructions": question}},
        )


def decision_answer(fmt: str, response: dict) -> tuple[float | None, float | None]:
    """(P(yes), confidence) from a recorded decision response; confidence only where the
    provider reports one on a yes/no question (Google). P(yes) is None when the question
    got no answer, or OpenAI's Decisions API declined it (a `refusal`)."""
    if fmt == OPENAI_DECISIONS_API:
        answer = next((a for a in response.get("answers") or [] if a.get("name") == DECISION_QUESTION_NAME), {})
        return answer.get("probability"), None
    if fmt in (TYPESAFE_DECISIONS, GOOGLE_DECISIONS):
        answer = (response.get("answers") or {}).get(DECISION_QUESTION_NAME) or {}
        return answer.get("noul"), answer.get("confidence")
    raise UnknownFormat(fmt)


def served_model(fmt: str, response: dict) -> str | None:
    """The model that answered, named the way the config names it (it can differ from an
    alias asked for); None when the provider doesn't say (Google). OpenAI's response
    leaves out our decision: prefix, so it's added back."""
    if fmt == OPENAI_DECISIONS_API and response.get("model"):
        return OPENAI_DECISIONS_PREFIX + response["model"]
    return response.get("model") if fmt == TYPESAFE_DECISIONS else None


def response_text(fmt: str, response: dict) -> str:
    """The text of a recorded model response (the JSON raw.events keeps), in any record
    format; a decision model's answers as JSON, since it writes no text."""
    if fmt == ANTHROPIC_MESSAGES:
        return "".join(block.get("text", "") for block in response.get("content", []) if block.get("type") == "text")
    if fmt == OPENAI_RESPONSES:
        return "".join(part.get("text", "") for part in output_texts(response))
    if fmt == OPENAI_CHAT:
        return response["choices"][0]["message"].get("content") or ""
    if fmt == GEMINI_INTERACTIONS:
        return "".join(part.get("text", "") for part in gemini_texts(response))
    if fmt in DECISION_FORMATS:
        return json.dumps(response.get("answers"))
    raise UnknownFormat(fmt)


def response_tokens(fmt: str, response: dict) -> tuple[int, int]:
    """(input, output) tokens of a recorded model response, in any record format. Input
    counts every prompt token, cached or not, so runs with and without caching compare."""
    usage = response.get("usage") or {}
    if fmt == ANTHROPIC_MESSAGES:
        # Anthropic's input_tokens leaves out the tokens written to or read from the cache.
        cached = (usage.get("cache_creation_input_tokens") or 0) + (usage.get("cache_read_input_tokens") or 0)
        return (usage.get("input_tokens") or 0) + cached, usage.get("output_tokens", 0)
    if fmt in (OPENAI_RESPONSES, TYPESAFE_DECISIONS, OPENAI_DECISIONS_API):
        return usage.get("input_tokens") or 0, usage.get("output_tokens") or 0
    if fmt == OPENAI_CHAT:
        return usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
    if fmt == GEMINI_INTERACTIONS:
        # Gemini counts thinking apart from output, and bills it as output.
        output = (usage.get("total_output_tokens") or 0) + (usage.get("total_thought_tokens") or 0)
        return usage.get("total_input_tokens") or 0, output
    if fmt == GOOGLE_DECISIONS:
        return usage.get("total_input_tokens") or 0, usage.get("total_output_tokens") or 0
    raise UnknownFormat(fmt)


def response_cache_tokens(fmt: str, response: dict) -> tuple[int, int]:
    """(read, written) prompt tokens of a recorded model response that came from or went to
    the provider's cache. Reads cost a fraction of input; Anthropic charges extra for
    writes. OpenAI's writes count as 0, so they're priced as plain input: Chat Completions
    doesn't report them, and the Responses API's `cache_write_tokens` (billed extra from
    GPT-5.6 on) isn't priced yet. Gemini reports no writes (free until 2027-01-12, then
    billed extra on Gemini 4 models). Decision calls are priced as plain input."""
    usage = response.get("usage") or {}
    if fmt == ANTHROPIC_MESSAGES:
        return usage.get("cache_read_input_tokens") or 0, usage.get("cache_creation_input_tokens") or 0
    if fmt == OPENAI_RESPONSES:
        return (usage.get("input_tokens_details") or {}).get("cached_tokens") or 0, 0
    if fmt == OPENAI_CHAT:
        return (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0, 0
    if fmt == GEMINI_INTERACTIONS:
        return usage.get("total_cached_tokens") or 0, 0
    if fmt in DECISION_FORMATS:
        return 0, 0
    raise UnknownFormat(fmt)


def response_stop(fmt: str, response: dict) -> str | None:
    """Why a recorded model response stopped, in Anthropic's terms for every format:
    "tool_use" (it asked for tools), "end_turn" (it answered), or the provider's own reason.
    None for a decision model: it answers in one step and is never cut off. The Responses
    API gives no stop reason: a response cut off is `incomplete`, with why (it wins over a
    tool call in it, whose arguments can be cut off too); else a function_call item in its
    output means it asked for tools. Gemini's Interactions API is read the same way: its
    `incomplete` is a reply cut off at the token limit."""
    if fmt == ANTHROPIC_MESSAGES:
        return response.get("stop_reason")
    if fmt == OPENAI_RESPONSES:
        if response.get("status") == "incomplete":
            return (response.get("incomplete_details") or {}).get("reason") or "incomplete"
        if function_calls(response):
            return "tool_use"
        return "end_turn" if response.get("status") == "completed" else response.get("status")
    if fmt == OPENAI_CHAT:
        reason = (response.get("choices") or [{}])[0].get("finish_reason")
        return {"tool_calls": "tool_use", "stop": "end_turn"}.get(reason, reason)
    if fmt == GEMINI_INTERACTIONS:
        if response.get("status") == "incomplete":
            return "max_tokens"
        if gemini_function_calls(response):
            return "tool_use"
        return "end_turn" if response.get("status") == "completed" else response.get("status")
    if fmt in DECISION_FORMATS:
        return None
    raise UnknownFormat(fmt)


def function_calls(response: dict) -> list[dict]:
    """The tool calls in a recorded Responses API response: its `function_call` items, in order."""
    return [item for item in response.get("output") or [] if item.get("type") == "function_call"]


def output_texts(response: dict) -> list[dict]:
    """The text parts of a recorded Responses API response's messages, in order. Reasoning
    items and refusals aren't text."""
    return [
        part
        for item in response.get("output") or []
        if item.get("type") == "message"
        for part in item.get("content") or []
        if part.get("type") == "output_text"
    ]


def gemini_function_calls(response: dict) -> list[dict]:
    """The tool calls in a recorded Gemini interaction: its `function_call` steps, in order."""
    return [step for step in response.get("steps") or [] if step.get("type") == "function_call"]


def gemini_texts(response: dict) -> list[dict]:
    """The text parts of a recorded Gemini interaction's model output steps, in order.
    Thought steps aren't text."""
    return [
        part
        for step in response.get("steps") or []
        if step.get("type") == "model_output"
        for part in step.get("content") or []
        if part.get("type") == "text"
    ]


# The API an LLM provider's calls go to, as a run's settings name it (runner.run_apis).
# A decision provider has one API, named by the provider.
_APIS = {
    ANTHROPIC: "anthropic_messages",
    OPENAI: OPENAI_RESPONSES,
    GEMINI: "gemini_interactions",
    COMPATIBLE: "chat_completions",
}


def api_for(model: str) -> str:
    """The API calls to `model` go to: anthropic_messages, openai_responses,
    gemini_interactions, chat_completions (an endpoint's), or a decision model's provider."""
    provider = provider_for(model)
    return _APIS.get(provider, provider)


def record_format(model: str) -> str:
    """The record format calls to `model` are recorded in, in raw.events."""
    return _FORMATS[provider_for(model)]


def make_judge(ref: ModelRef) -> Judge | DecisionJudge:
    if ref.provider == COMPATIBLE:
        return ChatCompletionsJudge(ref)
    judges = {
        ANTHROPIC: AnthropicJudge,
        OPENAI: OpenAIJudge,
        GEMINI: GeminiJudge,
        TYPESAFE: TypeSafeDecisionJudge,
        OPENAI_DECISIONS: OpenAIDecisionJudge,
        GOOGLE: GeminiDecisionJudge,
    }
    return judges[ref.provider]()


def openai_client() -> Any:
    import openai

    return openai.AsyncOpenAI()


# What the openai SDK reads from the environment when a client is built. For OpenAI's own
# API that's right; sent to another server, it would hand it the OpenAI key, organization,
# project and custom headers, so an endpoint's client is built without them.
_OPENAI_ENV = (
    "OPENAI_API_KEY",
    "OPENAI_ADMIN_KEY",
    "OPENAI_ORG_ID",
    "OPENAI_PROJECT_ID",
    "OPENAI_BASE_URL",
    "OPENAI_CUSTOM_HEADERS",
    "OPENAI_WEBHOOK_SECRET",
)
# The SDK needs some key; a local server that takes none gets this.
NO_KEY = "no-key"


def compatible_client(endpoint: Endpoint) -> Any:
    """An OpenAI SDK client for an endpoint: its base_url and its own key, and nothing the
    SDK would otherwise read from OPENAI_* variables."""
    import os

    import openai

    key = os.environ.get(endpoint.api_key_env) if endpoint.api_key_env else None
    saved = {name: os.environ.pop(name) for name in _OPENAI_ENV if name in os.environ}
    try:
        return openai.AsyncOpenAI(api_key=key or NO_KEY, base_url=endpoint.base_url)
    finally:
        os.environ.update(saved)


def gemini_client() -> Any:
    """Google's async client, for the Gemini agent and the Gemini Decisions judge. It reads
    GEMINI_API_KEY or GOOGLE_API_KEY."""
    from google import genai

    # Interactions and Decisions are on the v1beta API; the SDK defaults to v1.
    return genai.Client(http_options={"api_version": "v1beta"}).aio


# Each SDK's base class for an API error (and, for TypeSafe, for any error it raises).
_PROVIDER_ERRORS = (
    ("anthropic", "APIError"),
    ("openai", "APIError"),
    ("typesafe_sdk", "TypeSafeError"),
    ("google.genai._interactions_errors", "GeminiNextGenAPIClientError"),
)
_PROVIDER_NAMES = (("openai", "OpenAI"), ("typesafe_sdk", "TypeSafe"), ("google", "Google"), ("", "Anthropic"))


def _endpoint_host(exc: BaseException) -> str | None:
    """The server an OpenAI SDK error came from, when it isn't OpenAI's own API."""
    request = getattr(exc, "request", None)
    url = getattr(request, "url", None)
    host = getattr(url, "netloc", b"")
    host = host.decode() if isinstance(host, bytes) else str(host)
    return host if host and not host.endswith("openai.com") else None


def provider_error(exc: BaseException) -> str | None:
    """A provider's error for a model call (rejected, unauthorized, rate-limited,
    unreachable) as one line, or None when `exc` isn't one."""
    import importlib

    kinds = []
    for module, kind in _PROVIDER_ERRORS:
        try:
            kinds.append(getattr(importlib.import_module(module), kind))
        except ImportError:
            pass
    if not isinstance(exc, tuple(kinds)):
        return None
    module = type(exc).__module__
    name = next(label for prefix, label in _PROVIDER_NAMES if module.startswith(prefix))
    if name == "OpenAI" and (host := _endpoint_host(exc)):
        name = host  # an endpoint's error: openrouter.ai, localhost:11434
    body = getattr(exc, "body", None)
    if isinstance(body, list) and body:  # Google's Interactions API sends [{"error": {...}}]
        body = body[0]
    error = body.get("error", body) if isinstance(body, dict) else None
    message = (error.get("message") if isinstance(error, dict) else None) or getattr(exc, "message", None)
    # TypeSafe's errors call it `status`; Google's `status` is a word, so only an int counts.
    status = getattr(exc, "status_code", None) or getattr(exc, "status", None)
    status = status if isinstance(status, int) else None
    return f"{name} {f'rejected a model call (HTTP {status})' if status else 'could not be reached'}: {message or exc}"
