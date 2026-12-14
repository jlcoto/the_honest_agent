"""Reads `honest_agent_config.yml`: a project's non-secret settings, with one target per
agent being evaluated (like the targets in a dbt profile). It's optional -- without it, every setting comes
from flags, environment variables or built-in defaults, as before.

    results_path: ./honest_agent_results/results.duckdb   # shared by every target
    model: claude-haiku-5-5                               # can be overridden per target
    grading_model:                                        # so can this; a name, or the long form
      id: claude-sonnet-5-5
      effort: low
                                                          # or one per method: {extract_match: ..., llm_judge: ...}
    default_target: demo
    targets:
      demo:
        mcp_command: python mcp_server/server.py
        evals_dir: evals
      motherduck:
        mcp_url: https://api.motherduck.com/mcp
        bearer_token_env: MOTHERDUCK_TOKEN                # names the variable, never the secret
        evals_dir: evals_motherduck
        max_tool_steps: 10
    prices:                                               # optional: USD per million tokens
      claude-new-model: {input: 3.00, output: 15.00}        # for models the built-in table lacks
    endpoints:                                            # optional: OpenAI-compatible servers
      local:                                              # models on it: local:<model id>
        base_url: http://localhost:11434/v1
        api_key_env: LOCAL_API_KEY                        # names the variable; optional

A model is a name, or the long form {id, effort, request}: `request` is merged into each
call (on top of its endpoint's `request`), for a model on an endpoint only. A target's
model replaces the top-level one whole. openrouter is built in: openrouter:<model id>.

Precedence, per setting: command-line flag > environment variable > this file > built-in
default (applied in cli.py). Relative paths are resolved from the file's own folder, so a
run from a subfolder still finds them.

Any value can read an environment variable (from `.env` or the shell) the way dbt does,
so account URLs can stay out of a committed file:

    mcp_url: "{{ env_var('SNOWFLAKE_MCP_URL') }}"
    max_tool_steps: "{{ env_var('MAX_TOOL_STEPS', '10') }}"   # with a default

Top-level values are read when the file loads; a target's only when that target is used,
so an unset variable only matters for the target that needs it.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .models import BUILT_IN_ENDPOINTS, ENDPOINT_KINDS, OPENAI_DECISIONS_PREFIX, Endpoint, merged
from .prices import CUSTOM_PRICE_KEYS

CONFIG_FILE_NAME = "honest_agent_config.yml"
EXAMPLE_CONFIG_FILE_NAME = "honest_agent_config.example.yml"

# Settings any target can set, or the top level can set for every target.
_SHARED_KEYS = {"model", "grading_model", "max_tool_steps", "tool_timeout"}
_TOP_LEVEL_KEYS = _SHARED_KEYS | {"results_path", "default_target", "targets", "prices", "endpoints"}
# results_path stays top-level only: every agent's results go in one file, so one report
# covers every agent.
_TARGET_KEYS = _SHARED_KEYS | {
    "mcp_command",
    "mcp_url",
    "bearer_token_env",
    "evals_dir",
    "ignore_tools",
    "mcp_env",
    "agent_name",
    # The connection's database/schema, where a bare table name runs (provenance.py).
    "default_database",
    "default_schema",
}
# grading_model can name one model per grading method instead of one for both.
GRADING_METHODS = ("extract_match", "llm_judge")
# A model's long form: {id: claude-sonnet-5-5, effort: low, request: {...}}.
MODEL_KEYS = ("id", "effort", "request")
_ENDPOINT_KEYS = {"base_url", "api_key_env", "request", "kind"}
_PATH_KEYS = {"results_path", "evals_dir"}
_INT_KEYS = {"max_tool_steps", "tool_timeout"}

# dbt's `{{ env_var('NAME') }}` / `{{ env_var('NAME', 'default') }}`, single or double quotes.
_ENV_VAR = re.compile(r"""\{\{\s*env_var\(\s*(['"])([A-Za-z_][A-Za-z0-9_]*)\1\s*(?:,\s*(['"])(.*?)\3\s*)?\)\s*\}\}""")


class ConfigError(ValueError):
    pass


@dataclass
class Target:
    name: str
    # Only the settings the file actually sets; paths already resolved to absolute.
    settings: dict[str, Any] = field(default_factory=dict)


@dataclass
class Config:
    path: Path
    results_path: str | None
    default_target: str | None
    # Each target's settings as written: env_var() and paths are resolved by target().
    targets: dict[str, dict[str, Any]]
    shared: dict[str, Any]
    # `prices:`, by model name: USD per million tokens (prices.py).
    prices: dict[str, dict[str, float]] = field(default_factory=dict)
    # `endpoints:` by name, with the built-in openrouter.
    endpoints: dict[str, Endpoint] = field(default_factory=lambda: dict(BUILT_IN_ENDPOINTS))

    def target(self, name: str | None) -> Target:
        """The named target, else `default_target`, else the only target if there is one."""
        if name is None:
            name = self.default_target
        if name is None and len(self.targets) == 1:
            name = next(iter(self.targets))
        if name is None:
            raise ConfigError(
                f"{self.path.name} has several targets and no default_target. "
                f"Pick one with --target ({', '.join(self.targets)})."
            )
        if name not in self.targets:
            raise ConfigError(f"No target {name!r} in {self.path.name}. Targets: {', '.join(self.targets) or 'none'}.")
        where = f"target {name!r} in {self.path.name}"
        settings = _resolve_paths(_render(self.targets[name], where), self.path.parent)
        return Target(name, {**self.shared, **settings})


def find_config_file(start: Path) -> Path | None:
    """`honest_agent_config.yml` in `start` or the nearest parent folder, like .env."""
    for folder in (start, *start.parents):
        candidate = folder / CONFIG_FILE_NAME
        if candidate.is_file():
            return candidate
    return None


def missing_config_hint(start: Path) -> str:
    """When no config file is found, points to the example one (in `start` or a parent folder) to copy."""
    for folder in (start, *start.parents):
        example = folder / EXAMPLE_CONFIG_FILE_NAME
        if example.is_file():
            return f" Copy {example} to {folder / CONFIG_FILE_NAME} and fill in your own values."
    return ""


def yaml_error(name: str, exc: yaml.YAMLError) -> str:
    """A YAML syntax error as one line naming the file, e.g. "evals.yml isn't valid YAML
    (line 7, column 1): could not find expected ':'"; PyYAML's own says "<unicode string>"."""
    # Where the broken part starts (e.g. a key missing its ':'), else where PyYAML noticed.
    mark = getattr(exc, "context_mark", None) or getattr(exc, "problem_mark", None)
    where = f" (line {mark.line + 1}, column {mark.column + 1})" if mark else ""
    problem = getattr(exc, "problem", None) or str(exc)
    return f"{name} isn't valid YAML{where}: {problem}"


def load_config(path: Path) -> Config:
    try:
        doc = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(yaml_error(path.name, exc)) from exc
    if not isinstance(doc, dict):
        raise ConfigError(f"{path.name} must be a mapping of settings.")
    _check_flat_effort(doc, path.name)
    _check_keys(doc, _TOP_LEVEL_KEYS, f"{path.name}")
    _check_models(doc, path.name)
    raw_targets = doc.get("targets")
    prices = _prices(doc.get("prices"), path.name)
    endpoints = _endpoints(_render_value(doc.get("endpoints"), f"endpoints in {path.name}"), path.name)
    rest = {k: v for k, v in doc.items() if k not in ("targets", "prices", "endpoints")}
    doc = {**_render(rest, path.name), "targets": raw_targets}

    base = path.parent
    targets: dict[str, dict[str, Any]] = {}
    for name, settings in (doc.get("targets") or {}).items():
        settings = settings or {}
        where = f"target {name!r} in {path.name}"
        _check_flat_effort(settings, where)
        _check_keys(settings, _TARGET_KEYS, where)
        _check_models(settings, where)
        if settings.get("mcp_command") and settings.get("mcp_url"):
            raise ConfigError(f"Set either mcp_command or mcp_url in {where}, not both.")
        targets[str(name)] = settings

    default_target = doc.get("default_target")
    if default_target is not None and default_target not in targets:
        raise ConfigError(
            f"default_target {default_target!r} in {path.name} isn't one of its targets "
            f"({', '.join(targets) or 'none'})."
        )

    return Config(
        path=path,
        results_path=_resolve_paths(doc, base).get("results_path"),
        default_target=default_target,
        targets=targets,
        shared={key: doc[key] for key in _SHARED_KEYS if key in doc},
        prices=prices,
        endpoints=endpoints,
    )


def _check_flat_effort(settings: dict, where: str) -> None:
    """`effort` and `grading_effort` are set on their model now; the old keys stop the run
    with the long form to write instead."""
    for key, model_key in (("effort", "model"), ("grading_effort", "grading_model")):
        if key not in settings:
            continue
        model = settings.get(model_key)
        if isinstance(model, dict) and not set(model) & set(MODEL_KEYS):
            rewrite = f"add effort: {settings[key]} to each method's model under {model_key}"
        else:
            name = model.get("id") if isinstance(model, dict) else model
            rewrite = f"write\n  {model_key}:\n    id: {name or '<model>'}\n    effort: {settings[key]}"
        raise ConfigError(
            f"{key} in {where} is set on the model now: {rewrite}\n"
            f"(--{key.replace('_', '-')} still sets it for one run.)"
        )


def _check_models(settings: dict, where: str) -> None:
    if "model" in settings:
        _check_model(settings["model"], f"model in {where}")
    _check_grading_model(settings.get("grading_model"), where)


def _check_model(value: Any, where: str) -> None:
    """A model is a name, or the long form {id, effort, request}."""
    if isinstance(value, str) and value:
        return
    if not isinstance(value, dict):
        raise ConfigError(f"{where} must be a model name, or {{id: <model>, effort: ..., request: ...}}; got {value!r}")
    _check_keys(value, set(MODEL_KEYS), where)
    if not isinstance(value.get("id"), str) or not value["id"]:
        raise ConfigError(f"{where} needs id: the model's name.")
    if "request" in value and not isinstance(value["request"], dict):
        raise ConfigError(f"request in {where} must be a mapping of request settings.")


def _endpoints(section: Any, name: str) -> dict[str, Endpoint]:
    """`endpoints:`: each OpenAI-compatible server's base_url, the variable its key is in,
    request settings for every call, and its kind. An `openrouter` entry adds to the
    built-in one."""
    endpoints = dict(BUILT_IN_ENDPOINTS)
    if section is None:
        return endpoints
    if not isinstance(section, dict):
        raise ConfigError(f"endpoints in {name} must map endpoint names to their settings.")
    for key, values in section.items():
        where = f"endpoints.{key} in {name}"
        key = str(key)
        if key.lower() == OPENAI_DECISIONS_PREFIX.rstrip(":") or ":" in key or not key:
            raise ConfigError(f"{key!r} can't name an endpoint in {name}: pick another name.")
        if not isinstance(values, dict):
            raise ConfigError(f"{where} must set base_url (and optionally api_key_env, request, kind).")
        _check_keys(values, _ENDPOINT_KEYS, where)
        built_in = BUILT_IN_ENDPOINTS.get(key)
        base_url = values.get("base_url") or (built_in.base_url if built_in else None)
        if not isinstance(base_url, str) or not base_url:
            raise ConfigError(f"{where} needs base_url, e.g. http://localhost:11434/v1.")
        request = values.get("request") or {}
        if not isinstance(request, dict):
            raise ConfigError(f"request in {where} must be a mapping of request settings.")
        kind = values.get("kind", built_in.kind if built_in else None)
        if kind is not None and kind not in ENDPOINT_KINDS:
            raise ConfigError(f"kind in {where} must be {' or '.join(ENDPOINT_KINDS)}; got {kind!r}.")
        api_key_env = values.get("api_key_env", built_in.api_key_env if built_in else None)
        if api_key_env is not None and not isinstance(api_key_env, str):
            raise ConfigError(f"api_key_env in {where} names a variable; got {api_key_env!r}.")
        endpoints[key] = Endpoint(
            key, base_url, api_key_env, merged(built_in.request if built_in else {}, request), kind
        )
    return endpoints


def _prices(section: Any, name: str) -> dict[str, dict[str, float]]:
    """`prices:`: each model's input and output (required) and cache_read and cache_write
    (optional), in USD per million tokens."""
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise ConfigError(f"prices in {name} must map model names to their prices.")
    prices = {}
    for model, values in section.items():
        where = f"prices.{model} in {name}"
        if not isinstance(values, dict):
            raise ConfigError(f"{where} must set input and output (USD per million tokens).")
        _check_keys(values, set(CUSTOM_PRICE_KEYS), where)
        missing = [key for key in ("input", "output") if key not in values]
        if missing:
            raise ConfigError(f"{where} needs {' and '.join(missing)} (USD per million tokens).")
        for key, value in values.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise ConfigError(f"{key} in {where} must be a number of dollars per million tokens; got {value!r}.")
        prices[str(model)] = {key: float(value) for key, value in values.items()}
    return prices


def _render(settings: dict[str, Any], where: str) -> dict[str, Any]:
    """Replaces each `{{ env_var(...) }}` with the variable's value (or its default)."""
    rendered = {}
    for key, value in settings.items():
        rendered[key] = _render_value(value, f"{key} in {where}")
        if key in _INT_KEYS and isinstance(rendered[key], str):
            try:
                rendered[key] = int(rendered[key])
            except ValueError:
                # A value read from the environment isn't printed: the variable could hold a secret.
                names = [m.group(2) for m in _ENV_VAR.finditer(value)] if isinstance(value, str) else []
                got = f"check {', '.join(names)}" if names else f"got {rendered[key]!r}"
                raise ConfigError(f"{key} in {where} must be a whole number; {got}.") from None
    return rendered


def _render_value(value: Any, where: str) -> Any:
    if isinstance(value, list):
        return [_render_value(item, where) for item in value]
    if isinstance(value, dict):
        return {key: _render_value(item, where) for key, item in value.items()}
    if not isinstance(value, str):
        return value

    def substitute(match: re.Match) -> str:
        name, default = match.group(2), match.group(4)
        if name in os.environ:
            return os.environ[name]
        if default is not None:
            return default
        raise ConfigError(
            f"{where} reads env_var('{name}'), but {name} isn't set. Add it to .env or export it, "
            f"or give a default: env_var('{name}', '...')."
        )

    rendered = _ENV_VAR.sub(substitute, value)
    if "{{" in rendered:
        raise ConfigError(
            f"{where}: only {{{{ env_var('NAME') }}}} or {{{{ env_var('NAME', 'default') }}}} is supported."
        )
    return rendered


def required_env_vars(path: Path, target: str | None) -> list[str]:
    """Every variable the file's top level and the chosen target read with env_var() and no
    default, set or not, so `honest-agent debug` can name them all (loading the file stops
    at the first unset one). Read from the file as written, so it works when loading fails;
    empty when the file can't be read at all."""
    try:
        doc = yaml.safe_load(path.read_text()) or {}
    except (OSError, yaml.YAMLError):
        return []
    if not isinstance(doc, dict):
        return []
    targets = doc.get("targets") if isinstance(doc.get("targets"), dict) else {}
    name = target or doc.get("default_target") or (next(iter(targets)) if len(targets) == 1 else None)
    top_level = {key: value for key, value in doc.items() if key != "targets"}
    return list(dict.fromkeys(_env_var_names(top_level) + _env_var_names(targets.get(name) or {})))


def _env_var_names(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [name for item in value.values() for name in _env_var_names(item)]
    if isinstance(value, list):
        return [name for item in value for name in _env_var_names(item)]
    if not isinstance(value, str):
        return []
    return [match.group(2) for match in _ENV_VAR.finditer(value) if match.group(4) is None]


def _check_grading_model(value: Any, where: str) -> None:
    """grading_model is one model (a name or the long form), or a mapping from grading
    method to model; `id` says which, and both at once is an error."""
    if value is None:
        return
    per_method = isinstance(value, dict) and bool(set(value) & set(GRADING_METHODS))
    if per_method and "id" in value:
        raise ConfigError(
            f"grading_model in {where} sets both id and {', '.join(m for m in GRADING_METHODS if m in value)}: "
            "use id for one model, or one model per method."
        )
    if not per_method:
        if not isinstance(value, (str, dict)):
            raise ConfigError(
                f"grading_model in {where} must be a model name, or one per method: "
                f"{{{', '.join(f'{m}: <model>' for m in GRADING_METHODS)}}}."
            )
        _check_model(value, f"grading_model in {where}")
        return
    _check_keys(value, set(GRADING_METHODS), f"grading_model in {where}")
    for method, model in value.items():
        _check_model(model, f"grading_model.{method} in {where}")


def _check_keys(settings: dict, allowed: set[str], where: str) -> None:
    unknown = sorted(set(settings) - allowed)
    if unknown:
        raise ConfigError(
            f"Unknown setting(s) in {where}: {', '.join(unknown)}. Allowed: {', '.join(sorted(allowed))}."
        )


def _resolve_paths(settings: dict[str, Any], base: Path) -> dict[str, Any]:
    """Relative paths become relative to the config file's folder; a MotherDuck results
    database (md:<name>) isn't a path and stays as written."""
    return {
        key: str(base / value) if key in _PATH_KEYS and value is not None and not value.startswith("md:") else value
        for key, value in settings.items()
    }
