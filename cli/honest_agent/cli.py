from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from pathlib import Path

import click
from click.core import ParameterSource
from dotenv import find_dotenv, load_dotenv

from . import debug as debug_mod
from . import init as init_mod
from . import notify as notify_mod
from . import report as report_mod
from . import serve as serve_mod
from .config_file import (
    CONFIG_FILE_NAME,
    GRADING_METHODS,
    Config,
    ConfigError,
    Target,
    find_config_file,
    load_config,
    missing_config_hint,
    required_env_vars,
)
from .derive import derive_result
from .eval_loader import load_evals, nothing_selected, number_format_warnings, select_evals
from .mcp_client import DEFAULT_TOOL_TIMEOUT
from .models import (
    API_KEY_ENV,
    DEFAULT_GRADING_EFFORT,
    DEFAULT_MODELS,
    EFFORTS,
    GEMINI,
    PROVIDER_NAMES,
    SeveralKeys,
    UnknownModel,
    api_key_name,
    api_key_set,
    default_grading_model,
    default_model,
    default_providers,
    effort_unsupported,
    is_alias,
    is_decision_model,
    is_known,
    looks_less_capable,
    provider_for,
)
from .prices import PRICES_AS_OF, price_for
from .raw import read_records
from .runner import RunError, grader_shown, graders_label, run_evals, with_effort
from .storage import (
    RESULTS_TOKEN_ENV,
    connect,
    is_motherduck,
    motherduck_database,
    read_all_results,
    results_exist,
    write_derived,
)

DEFAULT_RESULTS_PATH = "./honest_agent_results/results.duckdb"
_RESULTS_PATH_HELP = (
    "Local DuckDB file where results are stored (created on first `run`), or a MotherDuck "
    f"database as md:<name>, opened with {RESULTS_TOKEN_ENV}."
)
DEFAULT_REPORT_DIR = "honest_agent_report"
DEFAULT_MAX_TOOL_STEPS = 5
_REPORT_DIR_HELP = "Report folder (web UI + data/report.json)."


@click.group()
@click.version_option(package_name="honest-agent", prog_name="honest-agent")
@click.option(
    "--env-file",
    envvar="HONEST_AGENT_ENV_FILE",
    type=click.Path(exists=True, dir_okay=False),
    default=None,
    help="Load settings and API keys from this file instead of the .env found from the current directory "
    "(or its parents). Variables already set in your shell take precedence.",
)
@click.option(
    "--config-file",
    envvar="HONEST_AGENT_CONFIG_FILE",
    type=click.Path(exists=True, dir_okay=False),
    default=None,
    help=f"Read settings and targets from this file instead of the {CONFIG_FILE_NAME} "
    "found from the current directory (or its parents).",
)
@click.pass_context
def main(ctx: click.Context, env_file: str | None, config_file: str | None):
    """honest-agent: run LLM evals against an agent, grade them, and store the results."""
    # usecwd: look from where the command runs, not from where honest-agent is installed --
    # otherwise a tool or editable install would find some other project's .env, or none.
    load_dotenv(env_file or find_dotenv(usecwd=True))
    ctx.obj = Path(config_file) if config_file else find_config_file(Path.cwd())


class UnsetVariables(click.ClickException):
    """Variables the chosen settings need that aren't set; `debug` lists them by name."""

    def __init__(self, names: list[str], message: str):
        super().__init__(message)
        self.names = names


def _config(ctx: click.Context) -> Config | None:
    path = ctx.find_root().obj
    if path is None:
        return None
    try:
        return load_config(path)
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc


def _results_path(ctx: click.Context, results_path: str | None) -> str:
    """--results-path, else the config file's results_path, else the default."""
    if results_path is None:
        config = _config(ctx)
        results_path = (config and config.results_path) or DEFAULT_RESULTS_PATH
    if is_motherduck(results_path):
        if "token" in results_path.lower():
            raise click.ClickException(
                f"Don't put a token in results_path; set {RESULTS_TOKEN_ENV} in .env instead, "
                "so it stays out of config files and shell history."
            )
        try:
            motherduck_database(results_path)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        if not os.environ.get(RESULTS_TOKEN_ENV):
            raise click.ClickException(
                f"{RESULTS_TOKEN_ENV} is not set. Results in MotherDuck ({results_path}) are opened with it: "
                "a read/write token for a service account, not the motherduck target's MOTHERDUCK_TOKEN."
            )
    return results_path


def _from_layers(ctx: click.Context, param: str, value, target: Target | None, key: str | None = None):
    """Applies flag > environment variable > config file > built-in default to one setting.
    `value` is what Click resolved (flag, env var, or its own default); the file only fills in
    when Click fell back to its default. An env var beating the file gets a note, so a stale
    variable in .env never overrides a target silently."""
    file_value = target.settings.get(key or param) if target else None
    source = ctx.get_parameter_source(param)
    if file_value is None or source is ParameterSource.COMMANDLINE:
        return value
    if source is ParameterSource.ENVIRONMENT:
        if value != file_value:
            click.echo(
                f"Note: {_envvar(ctx, param)} from the environment overrides target {target.name!r} "
                f"({key or param} in {CONFIG_FILE_NAME})."
            )
        return value
    return file_value


@dataclass
class Models:
    """The agent's and the grading model, with their efforts, as `run` uses them."""

    model: str | None  # None when no flag, file or API key names one
    # The grading model per method (extract_match, llm_judge); empty without a model.
    graders: dict[str, str]
    effort: str | None  # None: none is sent, so the provider's default applies
    grading_effort: str | None
    model_defaulted: bool  # no --model or model: picked from the API key
    grading_defaulted: bool  # no --grading-model or grading_model: the default judge

    @property
    def grading_models(self) -> list[str]:
        """Each grading model once, in method order."""
        return list(dict.fromkeys(self.graders.values()))

    def graders_shown(self) -> str:
        """The grading models as `run` and `debug` print them, each with its effort."""
        return graders_label({m: grader_shown(name, self.grading_effort) for m, name in self.graders.items()})


def _resolve_models(
    ctx: click.Context,
    layer: Target | None,
    model: str | None,
    grading_model: str | None,
    effort: str | None,
    grading_effort: str | None,
) -> Models:
    """Applies the layers to the models and efforts, then the defaults: the agent's model
    from the API key, a stronger judge from the agent's provider, and low grading effort
    (sent only to grading models that take one). grading_model is one model for both
    methods, or (in the config file) one per method; a method it leaves out gets the
    default. Stops when a model's name is one honest-agent doesn't recognise, an effort is
    set for a model known to reject it, or a decision model would have to extract a value."""
    model = _from_layers(ctx, "model", model, layer)
    model_defaulted = not model
    model = model or _default_model()
    grading_model = _from_layers(ctx, "grading_model", grading_model, layer)
    written = grading_model.values() if isinstance(grading_model, dict) else [grading_model]
    for name in [model, *written]:
        if name and not is_known(name):
            raise click.ClickException(str(UnknownModel(name)))
    grading_defaulted = not grading_model
    graders = {}
    if model:
        if is_decision_model(model):
            raise click.ClickException(
                f"{model} is a decision model: it answers yes/no questions, so it can't be the agent. "
                f"It can judge llm_judge evals (grading_model: llm_judge: in {CONFIG_FILE_NAME})."
            )
        chosen = grading_model if isinstance(grading_model, dict) else dict.fromkeys(GRADING_METHODS, grading_model)
        graders = {method: chosen.get(method) or default_grading_model(model) for method in GRADING_METHODS}
        if unset := [method for method, name in graders.items() if not name]:
            raise click.ClickException(
                f"honest-agent has no default grading model for {PROVIDER_NAMES[provider_for(model)]} agents yet. "
                f"Set one for {' and '.join(unset)} with --grading-model or grading_model: in {CONFIG_FILE_NAME}: "
                "a Claude or GPT model (llm_judge can also take a decision model)."
            )
        if gemini := [name for name in dict.fromkeys(graders.values()) if provider_for(name) == GEMINI]:
            raise click.ClickException(
                f"{gemini[0]} can't be the grading model: honest-agent can't grade with Gemini models yet. "
                "Choose a Claude or GPT model (llm_judge can also take gemini-decision-1)."
            )
    if graders and is_decision_model(graders["extract_match"]):
        raise click.ClickException(
            f"{graders['extract_match']} is a decision model: it can't extract a value, so it can't grade "
            f"extract_match evals. Set it for llm_judge only, and keep an LLM for extract_match:\n"
            f"  grading_model:\n    extract_match: {default_grading_model(model) or '<a Claude or GPT model>'}\n"
            f"    llm_judge: {graders['extract_match']}\n(in {CONFIG_FILE_NAME}; --grading-model sets both methods)"
        )
    effort = _effort_value(_from_layers(ctx, "effort", effort, layer), "effort")
    grading_effort = _effort_value(_from_layers(ctx, "grading_effort", grading_effort, layer), "grading_effort")
    # The default low effort skips models that reject one (runner.grading_effort_for); one
    # set explicitly for such a model stops the run below.
    grading_effort_set = grading_effort is not None
    grading_effort = grading_effort or DEFAULT_GRADING_EFFORT
    llm_graders = [name for name in dict.fromkeys(graders.values()) if not is_decision_model(name)]
    checks = [(model, effort, "effort")]
    if grading_effort_set:
        checks += [(name, grading_effort, "grading_effort") for name in llm_graders]
    for name, value, key in checks:
        if name and value and effort_unsupported(name):
            raise click.ClickException(
                f"{name} doesn't accept an effort setting, but {key} is {value}. "
                f"Remove {key} (--{key.replace('_', '-')}) or pick another model."
            )
    return Models(model, graders, effort, grading_effort, model_defaulted, grading_defaulted)


def _default_model() -> str | None:
    """The default model for the API key that's set; stops when several are."""
    try:
        return default_model(os.environ)
    except SeveralKeys as exc:
        keys = [API_KEY_ENV[provider] for provider in exc.providers]
        raise click.ClickException(
            f"{', '.join(keys[:-1])} and {keys[-1]} are {'both' if len(keys) == 2 else 'all'} set, "
            "so honest-agent won't pick a model for you. "
            f"Choose one with --model, HONEST_AGENT_MODEL, or model: in {CONFIG_FILE_NAME}."
        ) from None


def _effort_value(value: str | None, key: str) -> str | None:
    """An effort from a flag, variable or the config file, lowercased; the file's values
    aren't checked by Click, so they're checked here."""
    if value is None:
        return None
    value = str(value).lower()
    if value not in EFFORTS:
        raise click.ClickException(f"{key} must be one of {', '.join(EFFORTS)}; got {value!r}.")
    return value


GRADING_MODEL_DOCS = "https://thehonestagent.dev/docs/writing-evals/#choosing-the-grading-model"


def grading_model_warnings(models: Models) -> list[str]:
    """Warnings about the grading models: the agent's model grading its own answers, a
    lower tier grading it, or a decision model named by an alias, whose model can change
    between runs. The choice stays the user's: each warning says why and links the docs."""
    model = models.model
    if model is None:
        return []
    warnings = []
    for grading_model in models.grading_models:
        if is_alias(grading_model):
            warnings.append(
                f"The grading model {grading_model} is an alias: its grades can change when its vendor ships "
                f"a new version. Pin a version (e.g. jev-1.14.0) to keep them steady. More in {GRADING_MODEL_DOCS}"
            )
        elif model == grading_model:
            warnings.append(
                f"The agent and the grading model are both {model}. Models tend to favour their own "
                f"answers. More in {GRADING_MODEL_DOCS}"
            )
        elif looks_less_capable(grading_model, model):
            warnings.append(
                f"The grading model {grading_model} looks less capable than the agent's {model}. A judge "
                f"no more accurate than the model it grades gives a weaker signal. More in {GRADING_MODEL_DOCS}"
            )
    return warnings


def _missing_keys(models: Models) -> list[str]:
    """The API keys the agent's and the grading models' providers need that aren't set."""
    providers = dict.fromkeys(provider_for(name) for name in [models.model, *models.grading_models])
    return list(dict.fromkeys(api_key_name(p) for p in providers if not api_key_set(p, os.environ)))


def _envvar(ctx: click.Context, param: str) -> str:
    return next(p.envvar for p in ctx.command.params if p.name == param)


def _resolve_server(
    ctx: click.Context,
    command: str | None,
    url: str | None,
    bearer_token: str | None,
    target: Target | None,
) -> tuple[str | None, str | None, str | None]:
    """Picks the MCP server (stdio command or HTTP URL) and its bearer token from the first
    layer that names a server: flags, then environment variables, then the config file's
    target. The token follows the server it was set up for: a target's token comes from its
    `bearer_token_env`, and MCP_BEARER_TOKEN only applies to a server set by flag or env var --
    so a token for one vendor is never sent to another target's server. A --mcp-bearer-token
    flag still wins everywhere."""
    sources = {"command": ctx.get_parameter_source("mcp_command"), "url": ctx.get_parameter_source("mcp_url")}
    file_command = target.settings.get("mcp_command") if target else None
    file_url = target.settings.get("mcp_url") if target else None

    for layer in (ParameterSource.COMMANDLINE, ParameterSource.ENVIRONMENT):
        layer_command = command if sources["command"] is layer else None
        layer_url = url if sources["url"] is layer else None
        if not (layer_command or layer_url):
            continue
        if layer_command and layer_url:
            if layer is ParameterSource.COMMANDLINE:
                raise click.ClickException("Pass either --mcp-command (stdio) or --mcp-url (HTTP), not both.")
            raise click.ClickException(
                "Both MCP_COMMAND and MCP_URL are set in the environment (or .env). "
                "Pass --mcp-command or --mcp-url to choose one."
            )
        if layer is ParameterSource.ENVIRONMENT and (file_command or file_url):
            name = "MCP_COMMAND" if layer_command else "MCP_URL"
            click.echo(f"Note: {name} from the environment overrides target {target.name!r}'s MCP server.")
        return layer_command, layer_url, bearer_token

    if not (file_command or file_url):
        hint = missing_config_hint(Path.cwd()) if _config(ctx) is None else ""
        raise click.ClickException(
            f"--mcp-command or --mcp-url is required (or a target with mcp_command/mcp_url in {CONFIG_FILE_NAME})."
            + hint
        )
    if ctx.get_parameter_source("mcp_bearer_token") is ParameterSource.COMMANDLINE:
        return file_command, file_url, bearer_token
    token_env = target.settings.get("bearer_token_env")
    if token_env is None:
        return file_command, file_url, None
    if not os.environ.get(token_env):
        raise UnsetVariables(
            [token_env],
            f"{token_env} is not set. Target {target.name!r} reads its bearer token from it (bearer_token_env). "
            "Add it to .env or export it.",
        )
    return file_command, file_url, os.environ[token_env]


def _chosen_target(ctx: click.Context, target: str | None) -> tuple[Config | None, Target | None]:
    """The config file and the target `--target` names (or its default_target); None
    for either when there's no config file or it has no targets."""
    config = _config(ctx)
    if config is None and target is not None:
        raise click.ClickException(
            f"--target {target} needs a {CONFIG_FILE_NAME}, and none was found." + missing_config_hint(Path.cwd())
        )
    try:
        return config, config.target(target) if config and config.targets else None
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc


def _mcp_launch(
    config: Config | None, chosen: Target | None, mcp_command: str | None, mcp_env: tuple[str, ...]
) -> tuple[str | None, list[str]]:
    """The folder a stdio MCP server starts in and the variables it gets. A target's
    mcp_command runs from the config file's folder, wherever `run` is started, and like its
    token, a target's mcp_env belongs to its own server. Every variable must be set."""
    from_target = chosen is not None and mcp_command is not None and mcp_command == chosen.settings.get("mcp_command")
    mcp_cwd = str(config.path.parent) if from_target else None
    env_names = list(mcp_env) or (chosen.settings.get("mcp_env", []) if from_target else [])
    unset = [name for name in env_names if name not in os.environ]
    if unset:
        raise UnsetVariables(
            unset, f"{', '.join(unset)} not set, but the MCP server needs it (mcp_env). Add it to .env or export it."
        )
    return mcp_cwd, env_names


def _evals_dir(evals_dir: str | None, chosen: Target | None) -> str:
    """--evals-dir, else the target's evals_dir, else ./evals; it must exist."""
    evals_dir = evals_dir or (chosen and chosen.settings.get("evals_dir")) or "evals"
    if not Path(evals_dir).is_dir():
        raise click.ClickException(f"Evals folder {evals_dir} not found. Pass --evals-dir or set evals_dir.")
    return evals_dir


_SELECT_HELP = (
    "Only these evals, dbt-`--select`-style: an eval id (e.g. top_segment), tag:<tag> or "
    "category:<category>. Spaces mean OR, commas mean AND: "
    "'--select \"category:sales,tag:smoke top_segment\"' picks the sales evals tagged smoke, "
    "plus top_segment. `honest-agent ls` lists ids, categories and tags."
)
_EXCLUDE_HELP = "Leave out these evals (same syntax as --select), after --select."


def _options(*options):
    """Several click options as one decorator, so `run` and `debug` share them."""

    def decorate(command):
        for option in reversed(options):
            command = option(command)
        return command

    return decorate


_results_path_option = click.option("--results-path", default=None, help=_RESULTS_PATH_HELP)
_model_options = _options(
    click.option(
        "--model",
        envvar="HONEST_AGENT_MODEL",
        default=None,
        help="Model to evaluate (the agent under test): a Claude model, an OpenAI one (gpt-*, o3, ...), or a "
        "Gemini one (gemini-*). Only the API key for its provider is needed. Defaults to claude-haiku-5-5 if only "
        "ANTHROPIC_API_KEY is set, gpt-5.4-mini if only OPENAI_API_KEY is; with both set, a model must be given. "
        "A Gemini agent needs a grading model set too.",
    ),
    click.option(
        "--grading-model",
        envvar="HONEST_AGENT_GRADING_MODEL",
        default=None,
        help="Model for grading: it pulls the value out of the answer for extract_match evals and judges "
        "the answer for llm_judge ones (contains needs none). Defaults to a stronger model from the agent's "
        "provider: claude-sonnet-5-5 for Anthropic agents, gpt-6.2-sol for OpenAI ones. `run` warns when it's the "
        "agent's own model or looks less capable. Keeping it the same across runs keeps comparisons between "
        "agent models fair. This flag sets both methods; for one model per method, or a decision model "
        "(jev-1.14.0, gemini-decision-1, decision:gpt-6-luna) for llm_judge, set grading_model: in the config file.",
    ),
    click.option(
        "--effort",
        envvar="HONEST_AGENT_EFFORT",
        type=click.Choice(EFFORTS, case_sensitive=False),
        default=None,
        help="How much the agent's model thinks before it answers. Without it, none is sent and the "
        "provider's default applies. Part of what's evaluated: results are compared by model and effort.",
    ),
    click.option(
        "--grading-effort",
        envvar="HONEST_AGENT_GRADING_EFFORT",
        type=click.Choice(EFFORTS, case_sensitive=False),
        default=None,
        help="How much the grading model thinks before it grades, for both extract_match and llm_judge. "
        "Defaults to low, for the default grading model and one you choose; models that take no effort "
        "setting (and decision models) get none.",
    ),
)
_mcp_options = _options(
    click.option(
        "--mcp-command",
        envvar="MCP_COMMAND",
        default=None,
        help="Shell command launching a local MCP server over stdio, "
        'e.g. "python mcp_server/server.py". Mutually exclusive with --mcp-url; when given on the '
        "command line, it overrides an MCP_URL set in the environment.",
    ),
    click.option(
        "--mcp-url",
        envvar="MCP_URL",
        default=None,
        help="URL of a remote MCP server's streamable-HTTP endpoint. Mutually exclusive with "
        "--mcp-command; when given on the command line, it overrides an MCP_COMMAND set in the "
        "environment.",
    ),
    click.option(
        "--mcp-bearer-token",
        envvar="MCP_BEARER_TOKEN",
        default=None,
        help="[--mcp-url only] Bearer token sent as the Authorization header.",
    ),
    click.option(
        "--mcp-env",
        multiple=True,
        metavar="NAME",
        help="[--mcp-command only] Environment variable the local MCP server needs, e.g. MOTHERDUCK_TOKEN. "
        "Repeat for several. The server gets only these plus a minimal environment (PATH, HOME, ...), "
        "never the rest of .env. Defaults to the target's mcp_env.",
    ),
)


@main.command()
@click.option(
    "--target",
    "-t",
    default=None,
    help=f"Target (agent) from {CONFIG_FILE_NAME} to evaluate. Defaults to its default_target.",
)
@click.option(
    "--evals-dir",
    default=None,
    type=click.Path(exists=True, file_okay=False),
    help="Directory of eval YAML files. Defaults to the target's evals_dir, else ./evals.",
)
@_results_path_option
@_model_options
@click.option(
    "--max-tool-steps",
    type=click.IntRange(min=1),
    default=DEFAULT_MAX_TOOL_STEPS,
    help="Max steps per eval before giving up: each step is one model API call and the tool calls it asks for. "
    "If the model still wants to call tools when this is hit, that eval fails with a clear error "
    "instead of silently returning an empty answer.",
)
@click.option(
    "--tool-timeout",
    type=click.IntRange(min=1),
    default=DEFAULT_TOOL_TIMEOUT,
    help="Seconds a tool call may take before it's stopped. The agent gets an error result "
    "saying so and can try again or answer; the run goes on.",
)
@_mcp_options
@click.option(
    "--agent-name",
    envvar="HONEST_AGENT_AGENT_NAME",
    default=None,
    help="Label for the agent being evaluated (e.g. snowflake, motherduck), stored with every result "
    "so reports can filter by agent. Defaults to the target's agent_name or name, else the name the "
    "MCP server reports about itself.",
)
@click.option("--select", "-s", default=None, help=_SELECT_HELP)
@click.option("--exclude", default=None, help=_EXCLUDE_HELP)
@click.pass_context
def run(
    ctx: click.Context,
    target: str | None,
    evals_dir: str | None,
    results_path: str | None,
    model: str | None,
    grading_model: str | None,
    effort: str | None,
    grading_effort: str | None,
    max_tool_steps: int,
    tool_timeout: int,
    mcp_command: str | None,
    mcp_url: str | None,
    mcp_bearer_token: str | None,
    mcp_env: tuple[str, ...],
    agent_name: str | None,
    select: str | None,
    exclude: str | None,
):
    """Run every eval, grade the answers, and write results to storage.
    Exits 1 if any eval falls below its threshold, like a failing test."""
    config, chosen = _chosen_target(ctx, target)
    if chosen:
        click.echo(f"Target: {chosen.name} ({config.path})")

    # Without targets, the file's top-level model/grading_model/max_tool_steps/tool_timeout still apply.
    layer = chosen or (Target("config", config.shared) if config else None)
    models = _resolve_models(ctx, layer, model, grading_model, effort, grading_effort)
    max_tool_steps = _from_layers(ctx, "max_tool_steps", max_tool_steps, layer)
    tool_timeout = _from_layers(ctx, "tool_timeout", tool_timeout, layer)
    if tool_timeout < 1:
        raise click.ClickException(f"tool_timeout in {CONFIG_FILE_NAME} must be at least 1 second; got {tool_timeout}.")
    evals_dir = _evals_dir(evals_dir, chosen)
    if chosen:
        # A target names the agent: its agent_name, else the target's own name.
        named = Target(chosen.name, {"agent_name": chosen.settings.get("agent_name") or chosen.name})
        agent_name = _from_layers(ctx, "agent_name", agent_name, named)

    model = models.model
    if model is None:
        raise click.ClickException(
            "No model API key set. Add ANTHROPIC_API_KEY (Claude) or OPENAI_API_KEY (GPT) to .env, or export it."
        )
    if models.model_defaulted:
        click.echo(f"No --model given; using {model} ({API_KEY_ENV[provider_for(model)]} is set).")
    if models.grading_defaulted:
        click.echo(
            f"No --grading-model given; using {models.graders_shown()}, "
            f"the default for {PROVIDER_NAMES[provider_for(model)]} agents."
        )
    for warning in grading_model_warnings(models):
        click.echo(f"WARNING: {warning}")
    if missing := _missing_keys(models):
        raise click.ClickException(
            f"{' and '.join(missing)} not set. `honest-agent run` needs the API key for the provider of "
            f"--model ({model}) and the grading model ({graders_label(models.graders)}). Export it or add it to .env."
        )
    mcp_command, mcp_url, mcp_bearer_token = _resolve_server(ctx, mcp_command, mcp_url, mcp_bearer_token, chosen)
    mcp_cwd, env_names = _mcp_launch(config, chosen, mcp_command, mcp_env)

    try:
        failures = asyncio.run(
            run_evals(
                evals_dir=Path(evals_dir).resolve(),
                results_path=_results_path(ctx, results_path),
                model=model,
                max_tool_steps=max_tool_steps,
                tool_timeout=tool_timeout,
                mcp_command=mcp_command,
                mcp_url=mcp_url,
                mcp_bearer_token=mcp_bearer_token,
                select=select,
                exclude=exclude,
                agent_name=agent_name,
                target=chosen.name if chosen else None,
                ignore_tools=chosen.settings.get("ignore_tools", []) if chosen else [],
                default_database=chosen.settings.get("default_database") if chosen else None,
                default_schema=chosen.settings.get("default_schema") if chosen else None,
                mcp_cwd=mcp_cwd,
                mcp_env=env_names,
                graders=models.graders,
                effort=models.effort,
                grading_effort=models.grading_effort,
                prices=config.prices if config else None,
            )
        )
    except RunError as exc:
        raise click.ClickException(str(exc)) from exc
    if failures:
        ctx.exit(1)


@main.command("ls")
@click.option("--target", "-t", default=None, help=f"Target from {CONFIG_FILE_NAME} whose evals to list.")
@click.option(
    "--evals-dir",
    default=None,
    type=click.Path(exists=True, file_okay=False),
    help="Directory of eval YAML files. Defaults to the target's evals_dir, else ./evals.",
)
@click.option("--select", "-s", default=None, help=_SELECT_HELP)
@click.option("--exclude", default=None, help=_EXCLUDE_HELP)
@click.pass_context
def ls(ctx: click.Context, target: str | None, evals_dir: str | None, select: str | None, exclude: str | None):
    """List the evals a run would pick, with their id, category and tags, like `dbt ls`.
    Reads only the eval files: no model or MCP server."""
    _, chosen = _chosen_target(ctx, target)
    evals_dir = _evals_dir(evals_dir, chosen)
    try:
        definitions = select_evals(load_evals(Path(evals_dir)), select=select, exclude=exclude)
    except ValueError as exc:  # a bad eval file, or a SelectorError
        raise click.ClickException(str(exc)) from exc
    if not definitions:
        raise click.ClickException(nothing_selected(select, exclude))
    id_width = max(len(d.eval_id) for d in definitions)
    category_width = max(len(d.category) for d in definitions)
    for d in definitions:
        click.echo(f"{d.eval_id:<{id_width}}  {d.category:<{category_width}}  {', '.join(d.tags)}".rstrip())
    for warning in number_format_warnings(definitions):
        click.echo(f"WARNING: {warning}", err=True)


@main.command()
@click.option(
    "--target",
    "-t",
    default=None,
    help=f"Target (agent) from {CONFIG_FILE_NAME} to check. Defaults to its default_target.",
)
@click.option(
    "--evals-dir",
    default=None,
    type=click.Path(exists=True, file_okay=False),
    help="Directory of eval YAML files. Defaults to the target's evals_dir, else ./evals.",
)
@_results_path_option
@_model_options
@_mcp_options
@click.pass_context
def debug(
    ctx: click.Context,
    target: str | None,
    evals_dir: str | None,
    results_path: str | None,
    model: str | None,
    grading_model: str | None,
    effort: str | None,
    grading_effort: str | None,
    mcp_command: str | None,
    mcp_url: str | None,
    mcp_bearer_token: str | None,
    mcp_env: tuple[str, ...],
):
    """Check a project's setup, like `dbt debug`: the config file and target, the variables
    they need, the evals, the MCP server and the results store. Calls no model and runs no
    query: it lists the server's tools without calling one. Exits non-zero if a check fails."""
    from .mcp_client import describe_connection_error

    report = debug_mod.Report()
    config_path = ctx.find_root().obj
    # Variables are named, never shown. Loading the file stops at the first unset env_var(),
    # so they're all read from the file as written.
    needed = required_env_vars(config_path, target) if config_path else []
    missing = [name for name in needed if name not in os.environ]

    try:
        config, chosen = _chosen_target(ctx, target)
    except click.ClickException as exc:
        report.failed("Config", exc.message)
        if missing:
            report.failed("Variables", _not_set(missing))
        else:
            report.skipped("Variables", "the config file didn't load")
        for check in ("Evals", "MCP server", "Results store"):
            report.skipped(check, "the config file didn't load")
        _finish(ctx, report)
        return
    # The models and efforts, as `run` picks them. An effort a model rejects is a setting
    # to fix, so it fails the Config check.
    layer = chosen or (Target("config", config.shared) if config else None)
    try:
        models = _resolve_models(ctx, layer, model, grading_model, effort, grading_effort)
    except click.ClickException as exc:
        report.failed("Config", exc.message)
        # The models as written, so the API key check below can still name their keys. A
        # name honest-agent doesn't recognise has no provider, so no key: it's left out.
        try:
            model = _from_layers(ctx, "model", model, layer) or _default_model()
        except click.ClickException:  # several keys set: the Config check says so
            model = None
        if model and not is_known(model):
            model = None
        written = _from_layers(ctx, "grading_model", grading_model, layer)
        per_method = written if isinstance(written, dict) else dict.fromkeys(GRADING_METHODS, written)
        # A decision model as the agent has no default grading model.
        default = default_grading_model(model) if model and not is_decision_model(model) else None
        graders = (
            {m: name for m in GRADING_METHODS if (name := per_method.get(m) or default) and is_known(name)}
            if model
            else {}
        )
        models = Models(model, graders, None, None, True, True)
    else:
        model = models.model
        if config is None:
            report.ok("Config", f"no {CONFIG_FILE_NAME}; settings come from flags and environment variables")
        else:
            where = f"target {chosen.name}" if chosen else "no targets"
            report.ok("Config", f"{debug_mod.shown(config.path)}, {where}")
        for warning in grading_model_warnings(models):
            click.echo(f"{'':<24}WARNING: {warning}")

    # The API keys for the model and the grading model.
    if model is None:
        if not default_providers(os.environ):  # several set: the Config check already failed
            missing.append(" or ".join(API_KEY_ENV[provider] for provider in DEFAULT_MODELS))
    else:
        providers = dict.fromkeys(provider_for(name) for name in [model, *models.grading_models])
        needed += [api_key_name(p) for p in providers if api_key_set(p, os.environ)]
        missing += _missing_keys(models)
    # And what the MCP server needs: its bearer token, or its mcp_env.
    server_unset, server_error = [], None
    try:
        mcp_command, mcp_url, mcp_bearer_token = _resolve_server(ctx, mcp_command, mcp_url, mcp_bearer_token, chosen)
        mcp_cwd, env_names = _mcp_launch(config, chosen, mcp_command, mcp_env)
    except UnsetVariables as exc:
        server_unset = exc.names
        missing += exc.names
    except click.ClickException as exc:
        server_error = exc.message
    else:
        token_env = chosen.settings.get("bearer_token_env") if chosen else None
        if token_env and mcp_bearer_token is not None and mcp_bearer_token == os.environ.get(token_env):
            needed.append(token_env)
        needed += env_names
    if missing:
        report.failed("Variables", _not_set(missing))
    elif model is None:  # several providers' keys set, or a name it doesn't recognise: see Config
        report.skipped("Variables", "no model to check")
    else:
        # No grading model when the agent is a decision model, which the Config check refuses.
        graders = f", grading model {models.graders_shown()}" if models.graders else ""
        report.ok(
            "Variables", f"{', '.join(dict.fromkeys(needed))} set; model {with_effort(model, models.effort)}{graders}"
        )

    if model is not None:
        report.ok("Prices", price_sources(model, models.grading_models, config))

    try:
        evals_dir = _evals_dir(evals_dir, chosen)
        definitions = load_evals(Path(evals_dir))
        count = len(definitions)
    except click.ClickException as exc:
        report.failed("Evals", exc.message)
    except Exception as exc:  # a bad eval file: the loader's message, or the YAML parser's
        report.failed("Evals", str(exc))
    else:
        if count:
            report.ok("Evals", f"{count} eval{'' if count == 1 else 's'} in {debug_mod.shown(evals_dir)}")
            for warning in number_format_warnings(definitions):
                click.echo(f"{'':<24}WARNING: {warning}")
        else:
            report.failed("Evals", f"No evals found in {debug_mod.shown(evals_dir)}")

    if server_unset:
        report.skipped("MCP server", f"needs {', '.join(server_unset)}")
    elif server_error:
        report.failed("MCP server", server_error)
    else:
        try:
            name, tools = asyncio.run(debug_mod.mcp_server(mcp_command, mcp_url, mcp_bearer_token, mcp_cwd, env_names))
        except Exception as exc:
            report.failed("MCP server", describe_connection_error(exc))
        else:
            # The transport, not the command or URL: those can come from env_var().
            how = "stdio" if mcp_command else "HTTP"
            report.ok("MCP server", f"{name} over {how}, {tools} tool{'' if tools == 1 else 's'}")

    try:
        report.ok("Results store", debug_mod.results_store(_results_path(ctx, results_path)))
    except click.ClickException as exc:
        report.failed("Results store", exc.message)
    except Exception as exc:
        report.failed("Results store", str(exc))
    _finish(ctx, report)


def price_sources(model: str, grading_models: list[str], config: Config | None) -> str:
    """Where each model's price comes from, for `debug`: `claude-haiku-5-5 built-in (as of
    2026-10-28) · claude-new-model from honest_agent_config.yml`, or that it has none."""
    shown = []
    for name in dict.fromkeys([model, *grading_models]):
        _, source = price_for(name, config.prices if config else None)
        if source == "config":
            shown.append(f"{name} from {config.path.name}")
        elif source == "built-in":
            shown.append(f"{name} built-in (as of {PRICES_AS_OF})")
        else:
            shown.append(f"{name} no price (add it under prices: in {CONFIG_FILE_NAME})")
    return " · ".join(shown)


def _not_set(names: list[str]) -> str:
    return f"not set: {', '.join(dict.fromkeys(names))} (add to .env or export)"


def _finish(ctx: click.Context, report: debug_mod.Report) -> None:
    click.echo(report.summary())
    if debug_mod.FAILED in report.statuses:
        ctx.exit(1)


@main.command()
@click.option("--results-path", default=None, help=_RESULTS_PATH_HELP)
@click.option("--out", default=DEFAULT_REPORT_DIR, type=click.Path(file_okay=False), help=_REPORT_DIR_HELP)
@click.option(
    "--days",
    default=report_mod.DEFAULT_WINDOW_DAYS,
    show_default=True,
    type=click.IntRange(min=1),
    help="Include results from this many days before the latest run. Older results stay in the results file.",
)
@click.pass_context
def report(ctx: click.Context, results_path: str | None, out: str, days: int):
    """Write the report (web UI + recent results) to a folder."""
    results_path = _results_path(ctx, results_path)
    try:
        report_mod.generate(results_path, Path(out), days)
    except (FileNotFoundError, report_mod.ReportFolderError) as e:
        raise click.ClickException(str(e)) from e
    click.echo(f"Wrote {out}/. View it with `honest-agent serve --out {out}`.")


@main.command()
@click.option("--out", default=DEFAULT_REPORT_DIR, type=click.Path(exists=True, file_okay=False), help=_REPORT_DIR_HELP)
@click.option("--port", default=8000, type=int, help="Port to serve the report on, at http://127.0.0.1:<port>/.")
@click.option("--open-browser/--no-open-browser", default=True, help="Open the report in your browser.")
def serve(out: str, port: int, open_browser: bool):
    """Serve a generated report folder locally, the same way `dbt docs serve` does."""
    if not report_mod.is_report(Path(out)):
        raise click.ClickException(
            f"{out} isn't an honest-agent report folder, so `serve` won't publish it. "
            "Generate one with `honest-agent report`, or pass its folder with --out."
        )
    click.echo(f"Serving {out}/ at http://127.0.0.1:{port}/ (Ctrl+C to stop)")
    serve_mod.serve(Path(out), port, open_browser=open_browser)


@main.command()
@click.option(
    "--target",
    default=None,
    help=f"Target (agent) from {CONFIG_FILE_NAME} to alert on. Defaults to its default_target.",
)
@click.option("--results-path", default=None, help=_RESULTS_PATH_HELP)
@click.option(
    "--webhook-url", envvar="SLACK_WEBHOOK_URL", default=None, help="The Slack incoming webhook to post the alert to."
)
@click.option(
    "--report-url",
    envvar="HONEST_AGENT_REPORT_URL",
    default=None,
    help="Where the report is published, so the alert links to each failing eval.",
)
@click.pass_context
def notify(
    ctx: click.Context, target: str | None, results_path: str | None, webhook_url: str | None, report_url: str | None
):
    """Send a Slack alert if the target's most recent run had any eval below its threshold."""
    results_path = _results_path(ctx, results_path)
    if not webhook_url:
        raise click.ClickException("No Slack webhook URL. Pass --webhook-url or set SLACK_WEBHOOK_URL.")
    config = _config(ctx)
    if config is None and target is not None:
        raise click.ClickException(
            f"--target {target} needs a {CONFIG_FILE_NAME}, and none was found." + missing_config_hint(Path.cwd())
        )
    try:
        chosen = config.target(target) if config and config.targets else None
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc
    # Without targets there's one agent to alert on: whichever ran last.
    agent_name = (chosen.settings.get("agent_name") or chosen.name) if chosen else None
    notify_mod.notify_on_failures(results_path, webhook_url, agent_name, report_url)


@main.command()
@click.option("--server", type=click.Choice(list(init_mod.SERVERS)), help="The MCP server your agent uses.")
@click.option("--mcp-command", default=None, help="The command that starts a local MCP server (--server local).")
@click.option("--mcp-url", default=None, help="The MCP server's URL (any other --server); it goes into .env.")
@click.option("--target-name", default=None, help="The target's name. Defaults to the server's name.")
@click.option("--model-provider", type=click.Choice(list(init_mod.PROVIDERS)), help="anthropic (Claude) or openai.")
@click.option("--results", type=click.Choice(list(init_mod.RESULTS)), help="Where results live.")
@click.option("--results-db", default=None, help="The MotherDuck database for results (--results motherduck).")
@click.option("--no-input", is_flag=True, help="Ask nothing: use the flags given and the defaults.")
@click.option(
    "--example",
    is_flag=True,
    help=f"Instead, create {init_mod.EXAMPLE_FOLDER}/: a demo agent over sample data with six evals.",
)
@click.option(
    "--with-skill",
    is_flag=True,
    help="Add the setup skill for coding agents (asked otherwise). In a folder that already has "
    f"{CONFIG_FILE_NAME}, only adds it, or replaces it with this version's.",
)
def init(
    server: str | None,
    mcp_command: str | None,
    mcp_url: str | None,
    target_name: str | None,
    model_provider: str | None,
    results: str | None,
    results_db: str | None,
    no_input: bool,
    example: bool,
    with_skill: bool,
):
    """Write a new project's starter files: config, a first eval and .env."""
    if example:
        init_mod.prompt_example(model_provider, no_input, with_skill)
        return
    if with_skill and Path(CONFIG_FILE_NAME).exists():
        # An existing project: add the setup skill, or refresh it after an upgrade.
        click.echo(init_mod.skill_note(*init_mod.write_skill(Path.cwd())))
        return
    init_mod.prompt_project(
        server=server,
        mcp_command=mcp_command,
        mcp_url=mcp_url,
        target_name=target_name,
        model_provider=model_provider,
        results=results,
        results_db=results_db,
        no_input=no_input,
        with_skill=with_skill,
    )


@main.command()
@click.option("--results-path", default=None, help=_RESULTS_PATH_HELP)
@click.option("--run-id", default=None, help="Only rebuild this run.")
@click.pass_context
def rebuild(ctx: click.Context, results_path: str | None, run_id: str | None):
    """Re-derive results, SQL calls and traces from the raw record of past runs, after a
    change to how honest-agent scores or reads them. Calls no model: it costs nothing and
    uses each run's own settings and eval definitions. Runs recorded before honest-agent
    kept raw records are left as they are."""
    from .raw import has_raw_layer

    results_path = _results_path(ctx, results_path)
    if not results_exist(results_path):
        raise click.ClickException(f"No results file at {results_path}.")
    con = connect(results_path)
    try:
        if not has_raw_layer(con):
            raise click.ClickException("This results file has no raw records yet; nothing to rebuild.")
        where, params = ("where e.run_id = ? ", [run_id]) if run_id else ("", [])
        query = f"select e.result_id from raw.evals e {where}order by e.started_at"
        result_ids = [row[0] for row in con.execute(query, params).fetchall()]
        for result_id in result_ids:
            write_derived(con, [derive_result(con, result_id).row])
        runs = {row[0] for row in con.execute("select distinct run_id from raw.evals").fetchall()}
    finally:
        con.close()
    if run_id and not result_ids:
        raise click.ClickException(f"No raw records for run {run_id}.")
    click.echo(f"Rebuilt {len(result_ids)} result(s) from {1 if run_id else len(runs)} run(s) in {results_path}.")


@main.command()
@click.option("--results-path", default=None, help=_RESULTS_PATH_HELP)
@click.option("--run-id", default=None, help="Only show logs for this run.")
@click.option("--eval-id", default=None, help="Only show logs for this eval id.")
@click.option("--json", "as_json", is_flag=True, help="Print the raw records as JSON, exactly as stored.")
@click.pass_context
def logs(ctx: click.Context, results_path: str | None, run_id: str | None, eval_id: str | None, as_json: bool):
    """Print what each matching eval sent and received, call by call, as recorded: every
    model call, tool call and grading call with its request, response and timing. Scores
    and SQL summaries are in the report (`honest-agent report`)."""
    results_path = _results_path(ctx, results_path)
    records = read_records(results_path, run_id=run_id, eval_id=eval_id)
    if as_json:
        click.echo(json.dumps(records, indent=2, default=str))
        return
    if not records:
        derived = [
            r
            for r in read_all_results(results_path)
            if (run_id is None or r["run_id"] == run_id) and (eval_id is None or r["eval_id"] == eval_id)
        ]
        if derived:
            click.echo(
                "These results were recorded before honest-agent kept raw records, so there is no log "
                "to show. See them in the report (`honest-agent report`)."
            )
        else:
            click.echo("No matching logs found.")
        return

    def pretty(value: str | None) -> str:
        return json.dumps(json.loads(value), indent=2) if value is not None else "null"

    for record in records:
        run, evaluation = record["run"], record["eval"]
        click.echo(
            f"=== eval {evaluation['eval_id']} (run {evaluation['run_id']}, result {evaluation['result_id']}) ==="
        )
        click.echo(
            f"{run['agent_name']} · {run['model']} · grading model {run['judge_model']} "
            f"· started {evaluation['started_at']}"
        )
        for event in record["events"]:
            provider = f" ({event['provider']})" if event["provider"] else ""
            click.echo(f"--- #{event['seq']} {event['kind']}{provider} · {event['duration_ms']} ms")
            if event["request"] is not None:
                click.echo(f"request: {pretty(event['request'])}")
            if event["response"] is not None:
                click.echo(f"response: {pretty(event['response'])}")
            if event["error"]:
                click.echo(f"error: {event['error']}")
        click.echo()


if __name__ == "__main__":
    main()
