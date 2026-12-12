"""The rules honest-agent knows about models, all by name: which provider a model comes
from, which API key that provider reads, the defaults when no model is given, which
models take an effort setting, and the tiers behind the "less capable judge" warning.
llm.py makes the calls; this module only decides.
"""

from __future__ import annotations

from collections.abc import Mapping

ANTHROPIC = "anthropic"
OPENAI = "openai"
GEMINI = "gemini"
# Decision models: they answer a yes/no question with a probability, never with text, so
# they can judge an answer (llm_judge) but not pull a value out of it (extract_match).
TYPESAFE = "typesafe"
OPENAI_DECISIONS = "openai_decisions"
GOOGLE = "google"
DECISION_PROVIDERS = (TYPESAFE, OPENAI_DECISIONS, GOOGLE)
API_KEY_ENV = {
    ANTHROPIC: "ANTHROPIC_API_KEY",
    OPENAI: "OPENAI_API_KEY",
    TYPESAFE: "TYPESAFE_API_KEY",
    OPENAI_DECISIONS: "OPENAI_API_KEY",
    GOOGLE: "GEMINI_API_KEY",
    GEMINI: "GEMINI_API_KEY",
}
# Google's SDK also reads GOOGLE_API_KEY (and prefers it when both are set).
_OTHER_KEY_ENV = {GOOGLE: ("GOOGLE_API_KEY",), GEMINI: ("GOOGLE_API_KEY",)}
_OPENAI_PREFIXES = ("gpt-", "chatgpt-", "o1", "o3", "o4")
# gpt-6-luna is both a chat model and the Decisions API's model, so the Decisions one is
# written with this prefix; plain gpt-6-luna stays the chat model.
OPENAI_DECISIONS_PREFIX = "decision:"
# How a name starts says which provider it's from. A name with none of these starts is a
# typo, or a model from a provider honest-agent doesn't support, so it stops the run.
KNOWN_PREFIXES = ("claude-", "gemini-", "jev-", OPENAI_DECISIONS_PREFIX, *_OPENAI_PREFIXES)
# How messages name the providers whose models can be the agent.
PROVIDER_NAMES = {ANTHROPIC: "Anthropic", OPENAI: "OpenAI", GEMINI: "Google"}


class UnknownModel(ValueError):
    """A model name that starts like none of the providers' names."""

    def __init__(self, model: str):
        prefixes = f"{', '.join(KNOWN_PREFIXES[:-1])} or {KNOWN_PREFIXES[-1]}"
        super().__init__(f"honest-agent doesn't recognise the model {model}. Supported models start with {prefixes}.")


def provider_for(model: str) -> str:
    """The provider behind a model name: Anthropic for claude-*, TypeSafe for jev-*, Google's
    Decisions API for gemini-decision-*, Google's Gemini for the other gemini-* names,
    OpenAI's Decisions API for decision:<model>, OpenAI for GPT/o-series names
    (gpt-5.4-mini, o3, ...). Raises UnknownModel for any other name."""
    name = model.lower()
    if name.startswith("claude-"):
        return ANTHROPIC
    if name.startswith("jev-"):
        return TYPESAFE
    if name.startswith("gemini-decision"):
        return GOOGLE
    if name.startswith("gemini-"):
        return GEMINI
    if name.startswith(OPENAI_DECISIONS_PREFIX):
        return OPENAI_DECISIONS
    if name.startswith(_OPENAI_PREFIXES):
        return OPENAI
    raise UnknownModel(model)


def is_known(model: str) -> bool:
    """Whether `model` starts like a name of a provider honest-agent supports."""
    return model.lower().startswith(KNOWN_PREFIXES)


def is_decision_model(model: str) -> bool:
    """Whether `model` is a decision model (it answers yes/no with a probability)."""
    return provider_for(model) in DECISION_PROVIDERS


# TypeSafe's aliases move to each new release; jev-1.14.0 and the like stay put.
_ALIASES = ("jev-latest", "jev-preview")


def is_alias(model: str) -> bool:
    """Whether `model` is a vendor alias whose model can change between runs."""
    return model.lower() in _ALIASES


def api_key_set(provider: str, environ: Mapping[str, str]) -> bool:
    """Whether a key `provider`'s SDK reads is set."""
    return any(environ.get(name) for name in (API_KEY_ENV[provider], *_OTHER_KEY_ENV.get(provider, ())))


def api_key_name(provider: str) -> str:
    """The key to name in messages: `GEMINI_API_KEY (or GOOGLE_API_KEY)` for Google."""
    others = _OTHER_KEY_ENV.get(provider)
    return f"{API_KEY_ENV[provider]} (or {' or '.join(others)})" if others else API_KEY_ENV[provider]


# How much a model thinks before it answers, for the agent (`effort`) and the judge
# (`grading_effort`). The three levels both providers accept on their current models;
# Anthropic's API calls it `effort`, OpenAI's `reasoning.effort` (`reasoning_effort` on
# Chat Completions).
EFFORTS = ("low", "medium", "high")

# Models known to reject an effort setting, so a run stops before the first call instead
# of failing in it: Claude Haiku 4.5 and Sonnet 4.5 take only a thinking budget (which
# honest-agent doesn't send), Claude 3 models neither, and OpenAI's models that don't
# reason (GPT-4.x, GPT-4o, ChatGPT) have no reasoning effort.
_NO_EFFORT_PREFIXES = ("claude-haiku-4-5", "claude-sonnet-4-5", "claude-3", "gpt-4", "chatgpt-")


def effort_unsupported(model: str) -> bool:
    """Whether `model` is known to reject an effort setting."""
    return model.lower().startswith(_NO_EFFORT_PREFIXES)


# Used when --model isn't given: a small, cheap model from whichever provider has a key.
DEFAULT_MODELS = {ANTHROPIC: "claude-haiku-5-5", OPENAI: "gpt-5.4-mini", GEMINI: "gemini-3.8-flash"}


# Used when --grading-model isn't given: a stronger model than the default agent, from the
# agent's own provider (so one API key is enough). Never the agent's model by default: a
# model grading its own answers tends to favour them.
DEFAULT_GRADING_MODELS = {ANTHROPIC: "claude-sonnet-5-5", OPENAI: "gpt-6.2-sol", GEMINI: "gemini-4-hydrogen"}
# The default judge's effort: grading against an expected answer needs little thinking.
DEFAULT_GRADING_EFFORT = "low"


def default_grading_model(model: str) -> str:
    """The default judge for an agent running `model`."""
    return DEFAULT_GRADING_MODELS[provider_for(model)]


# A rough capability rank by model tier, within one provider, from words in the name. Only
# tiers the providers present as steps up; a name with none of them has no rank, and
# models from two providers aren't compared.
_TIERS = {
    ANTHROPIC: (("haiku", 1), ("sonnet", 2), ("opus", 3), ("fable", 4), ("mythos", 4)),
    OPENAI: (("nano", 0), ("mini", 1), ("luna", 1), ("sol", 2), ("astra", 3)),
    # Google doesn't rank Gemini 4's models; by price, Hydrogen < Neon < Carbon, all above
    # the Flash ones. flash-lite comes before flash: the first word found wins.
    GEMINI: (("flash-lite", 0), ("flash", 1), ("pro", 2), ("hydrogen", 2), ("neon", 3), ("carbon", 4)),
}


def tier(model: str) -> int | None:
    """`model`'s tier within its provider (Haiku < Sonnet < Opus; Luna < Sol < Astra), or
    None when the name doesn't say."""
    name = model.lower()
    return next((rank for word, rank in _TIERS[provider_for(model)] if word in name), None)


def looks_less_capable(grading_model: str, model: str) -> bool:
    """Whether the grading model is from a lower tier than the agent's, same provider.
    Decision models aren't ranked against the LLMs they grade."""
    if provider_for(grading_model) != provider_for(model) or is_decision_model(grading_model):
        return False
    judge, agent = tier(grading_model), tier(model)
    return judge is not None and agent is not None and judge < agent


class SeveralKeys(Exception):
    """More than one provider's API key is set and no model is given."""

    def __init__(self, providers: list[str]):
        super().__init__(providers)
        self.providers = providers


def default_providers(environ: Mapping[str, str]) -> list[str]:
    """The providers with a default model whose API key is set."""
    return [provider for provider in DEFAULT_MODELS if api_key_set(provider, environ)]


def default_model(environ: Mapping[str, str]) -> str | None:
    """The default model of the one provider whose API key is set, or None when no key is.
    Raises SeveralKeys when more than one is: which provider runs is the user's choice,
    not an order honest-agent picks."""
    providers = default_providers(environ)
    if len(providers) > 1:
        raise SeveralKeys(providers)
    return DEFAULT_MODELS[providers[0]] if providers else None
