"""Runs an eval run: loads the evals, connects to the agent's MCP server, runs and grades each
eval while recording every call (raw layer), and writes the results. The CLI (`honest-agent run`)
resolves the settings and calls `run_evals`; anything else can call it the same way.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import click

from .agent_runner import AgentClient
from .config_file import CONFIG_FILE_NAME
from .derive import CUT_OFF_ANSWER, derive_result, recorded_answer
from .eval_loader import (
    EvalDefinition,
    SelectorError,
    load_evals,
    nothing_selected,
    number_format_warnings,
    select_evals,
)
from .grading import DECISION_QUESTION, GRADING_MAX_TOKENS, GRADING_SCHEMAS, NOT_GRADED, grading_prompt, judge_state
from .llm import (
    OPENAI_CHAT,
    DecisionJudge,
    Judge,
    api_for,
    compatible_client,
    endpoint_body,
    make_judge,
    provider_error,
    record_format,
)
from .mcp_client import DEFAULT_TOOL_TIMEOUT
from .models import COMPATIBLE, GEMINI, OPENAI, ModelRef, is_decision_model, pinned
from .prices import PRICES_AS_OF, price_for, usd
from .progress import Progress
from .raw import RunRecorder
from .sql_guard import ReadOnlySQL
from .storage import connect, write_derived
from .thresholds import error_reason, failing_rows, is_error


class RunError(Exception):
    """A run that can't start or go on, for a reason the user can fix; the CLI shows its message."""


class GradingRejected(RunError):
    """An endpoint refused a grading request: it doesn't take what grading needs (JSON
    following a schema), so every eval would fail the same way."""

    def __init__(self, grader: ModelRef, message: str):
        super().__init__(
            f"{grader.name} can't grade: {message}\nIts endpoint may not support JSON schema output. "
            "Pick another grading model; the results graded so far are stored."
        )


def _rejected(exc: BaseException) -> bool:
    """Whether a provider refused the request itself (HTTP 400 or 422), not a key, a limit or an outage."""
    return getattr(exc, "status_code", None) in (400, 422)


async def eval_loop(
    agent: AgentClient,
    definitions: list[EvalDefinition],
    graders: dict[str, ModelRef],
    judges: dict[str, Judge | DecisionJudge],
    run_id: str,
    recorder: RunRecorder,
    con,
    tool_timeout: int = DEFAULT_TOOL_TIMEOUT,
) -> list[dict]:
    """Runs and grades each eval, recording every call as it returns (raw layer), then
    derives the eval's results from that record and writes them before the next one.
    `graders` maps each grading method to its model; `judges` each model's name to its client."""
    rows: list[dict] = []
    async with Progress([d.eval_id for d in definitions]) as progress:
        for definition in definitions:
            progress.start(definition.eval_id)
            warnings: list[str] = []
            result_id = str(uuid.uuid4())
            record = recorder.start_eval(result_id, run_id, definition)
            try:
                await agent.run(definition.prompt, record)
                answer, hit_turn_limit = recorded_answer(con, result_id)
                if hit_turn_limit:
                    warnings.append(f"{definition.eval_id} hit the step limit without a final answer.")
                elif answer.startswith(CUT_OFF_ANSWER):
                    warnings.append(f"{definition.eval_id}: {answer}")
                method = definition.grading_method
                grader = graders.get(method)
                if hit_turn_limit:
                    pass  # nothing to grade: derive.py fails it as STEP_LIMIT, without a paid call
                elif grader is not None and is_decision_model(grader.name):
                    # A decision model answers one yes/no question about the llm_judge
                    # state; derive.py turns its P(yes) into pass/fail.
                    state = judge_state(answer, definition.expected_answer, definition.prompt)
                    await record.call(
                        "grading_call",
                        record_format(grader.name),
                        {"model": grader.name, "state": state, "question": DECISION_QUESTION},
                        judges[grader.name].decide(state, DECISION_QUESTION, grader.name),
                    )
                elif prompt := grading_prompt(method, answer, definition.expected_answer, definition.prompt):
                    schema = GRADING_SCHEMAS[method]
                    request = {
                        "model": grader.name,
                        "max_tokens": GRADING_MAX_TOKENS,
                        "prompt": prompt,
                        "schema": schema,
                    }
                    if grader.effort:
                        request["effort"] = grader.effort
                    try:
                        await record.call(
                            "grading_call",
                            record_format(grader.name),
                            request,
                            judges[grader.name].complete(
                                prompt,
                                model=grader.name,
                                max_tokens=GRADING_MAX_TOKENS,
                                schema=schema,
                                effort=grader.effort,
                            ),
                        )
                    except Exception as exc:
                        if grader.endpoint and _rejected(exc):
                            # Every eval would fail the same way: the grading request itself
                            # is what the endpoint refuses (often the JSON schema), so stop.
                            raise GradingRejected(grader, error_message(exc)) from exc
                        raise
                derived = derive_result(con, result_id)
            except GradingRejected as exc:
                record.eval_error(str(exc).split("\n")[0])
                write_derived(con, [derive_result(con, result_id).row])
                progress.error(definition.eval_id, str(exc).split("\n")[0], warnings)
                raise
            except Exception as exc:
                # One eval's failure (a provider or MCP error) never stops the run: it's
                # stored as an errored result, without scores, and the next eval runs.
                message = error_message(exc)
                record.eval_error(message)
                derived = derive_result(con, result_id)
                write_derived(con, [derived.row])
                progress.error(definition.eval_id, message, warnings)
                rows.append(derived.row)
                continue
            write_derived(con, [derived.row])
            # A step limit has its own warning above.
            not_graded = (derived.row.get("accuracy_rationale") or "").startswith(NOT_GRADED)
            if not_graded and not derived.row["hit_step_limit"]:
                warnings.append(f"{definition.eval_id}: {derived.row['accuracy_rationale']}")
            if derived.timed_out:
                calls = "1 tool call was" if derived.timed_out == 1 else f"{derived.timed_out} tool calls were"
                warnings.append(f"{definition.eval_id}: {calls} stopped after {tool_timeout}s (tool_timeout).")
            for sql in derived.unparsed:
                warnings.append(f"couldn't parse this SQL, so it doesn't count toward provenance: {sql[:80]!r}")
            progress.finish(derived.row, warnings)
            rows.append(derived.row)
    return rows


def failure_summary(rows: list[dict], failures: list[dict]) -> list[str]:
    """The end of `run`'s output: the evals that stopped with an error, then those below
    threshold, each with why; or that every eval met its thresholds."""
    if not failures:
        return ["All evals met their thresholds."]
    lines = []
    errored = [f for f in failures if is_error(f)]
    if errored:
        lines.append(f"{len(errored)}/{len(rows)} eval(s) stopped with an error this run:")
        lines += [f"  - {f['eval_id']}: {error_reason(f)}" for f in errored]
    below = [f for f in failures if not is_error(f)]
    if below:
        lines.append(f"{len(below)}/{len(rows)} eval(s) below threshold this run:")
        for f in below:
            bits = []
            if not f["accuracy_pass"]:
                bits.append(accuracy_shortfall(f))
            if not f["provenance_pass"]:
                bits.append(f"provenance {f['provenance_score']:.2f} < {f['provenance_min_score']}")
            lines.append(f"  - {f['eval_id']}: {', '.join(bits)}")
    return lines


def accuracy_shortfall(row: dict) -> str:
    """Why accuracy failed: `accuracy 0.40 < 0.8`, or for a decision model, which gives
    pass/fail, the chance it gave: `accuracy fail, 32% chance it's correct (min 0.8)`."""
    if row.get("accuracy_confidence") is not None:
        return f"accuracy fail, {row['accuracy_confidence']:.0%} chance it's correct (min {row['accuracy_min_score']})"
    return f"accuracy {row['accuracy_score']:.2f} < {row['accuracy_min_score']}"


def error_message(exc: BaseException) -> str:
    """Why an eval stopped, as one line: a provider's own words when it refused or
    couldn't be reached, else the exception's type and message."""
    return provider_error(exc) or f"{type(exc).__name__}: {exc}"


def with_effort(model: str, effort: str | None) -> str:
    """A model as the run reports it: `claude-sonnet-5-5 (low effort)`, or just the name
    when no effort is sent and the provider's default applies."""
    return f"{model} ({effort} effort)" if effort else model


def grader_shown(ref: ModelRef) -> str:
    """A grading model as the run reports it: with the effort it's sent, or `(decision
    model)`, which takes none."""
    if is_decision_model(ref.name):
        return f"{ref.name} (decision model)"
    return with_effort(ref.name, ref.effort)


def saved_endpoints(agent: ModelRef, graders: dict[str, ModelRef]) -> dict:
    """The endpoints a run's models are on, and the request settings each role (the agent,
    each grading method) sent: what a later run must match to compare. Keyed by role, as
    `apis` is, since the agent and a judge can share a name but not a pin. Never a key,
    only the variable it's in."""
    roles = {"agent": agent} | graders
    refs = list(roles.values())
    endpoints = {
        ref.endpoint.name: {
            "base_url": ref.endpoint.base_url,
            "kind": ref.endpoint.kind,
            "api_key_env": ref.endpoint.api_key_env,
            "reports_cost": ref.endpoint.reports_cost,
        }
        for ref in refs
        if ref.endpoint
    }
    requests = {role: endpoint_body(ref) for role, ref in roles.items() if ref.endpoint}
    return {"endpoints": endpoints, "requests": requests} if endpoints else {}


def unpinned_warnings(con, run_id: str, agent: ModelRef, graders: dict[str, ModelRef]) -> list[str]:
    """For each OpenRouter model not pinned to a host (pinned()), which hosts served its
    calls this run, and any model that answered in its place (a fallback). It doesn't stop
    the run: the hosts are recorded per call, and this says the run may not repeat. A call
    counts for the model of its role (the agent, or its eval's grading method), so a pinned
    agent and an unpinned judge with the same name are told apart."""
    roles = {"agent": agent} | graders
    loose = {role: ref for role, ref in roles.items() if ref.endpoint and ref.endpoint.reports_cost and not pinned(ref)}
    if not loose:
        return []
    rows = con.execute(
        """
        select
            case when e.kind = 'model_call' then 'agent' else v.definition::json ->> 'grading_method' end,
            e.response ->> 'provider',
            e.response ->> 'model',
            count(*)
        from raw.events e
        join raw.evals v using (result_id)
        where v.run_id = ? and e.provider = ? and e.response is not null
          and e.kind in ('model_call', 'grading_call')
        group by all
        order by 4 desc
        """,
        [run_id, OPENAI_CHAT],
    ).fetchall()
    hosts: dict[str, dict[str, int]] = {}
    fallbacks: dict[str, set[str]] = {}
    for role, host, answered, calls in rows:
        if role not in loose:
            continue
        name = loose[role].name
        hosts.setdefault(name, {})
        hosts[name][host or "an unnamed host"] = hosts[name].get(host or "an unnamed host", 0) + calls
        if answered and answered != loose[role].model_id:
            fallbacks.setdefault(name, set()).add(answered)
    warnings = []
    for name, served in hosts.items():
        listed = [f"{host} ({n} call{'' if n == 1 else 's'})" for host, n in served.items()]
        where = listed[0] if len(listed) == 1 else f"{', '.join(listed[:-1])} and {listed[-1]}"
        line = f"{name} wasn't pinned to a host. OpenRouter served it from {where}."
        if name in fallbacks:
            line += f" Some calls were answered by {', '.join(sorted(fallbacks[name]))} instead."
        warnings.append(line)
    return warnings


def saved_prices(model: str, graders: dict[str, str], custom: dict | None) -> dict:
    """The prices a run saves for its models, the agent's and each grading model (None for
    one without a price), so its cost keeps them when the table changes."""
    models = {}
    for name in (model, *graders.values()):
        price, source = price_for(name, custom)
        models[name] = {**price.to_dict(), "source": source} if price else None
    return {"as_of": PRICES_AS_OF, "models": models}


def run_apis(model: str, graders: dict[str, str]) -> dict[str, str]:
    """The API of the agent's model and of each method's grading model, which a run saves:
    the same model can go to another API after an update (OpenAI's moved from Chat
    Completions to the Responses API), so runs before and after compare."""
    return {"agent": api_for(model), **{method: api_for(name) for method, name in graders.items()}}


def graders_label(graders: dict[str, str]) -> str:
    """The grading models as one line: the model, or `extract_match claude-sonnet-5-5 ·
    llm_judge jev-1.14.0` when the two methods use different ones."""
    names = set(graders.values())
    if len(names) == 1:
        return next(iter(names))
    return " · ".join(f"{method} {name}" for method, name in graders.items())


def cost_line(rows: list[dict], model: str, grading_model: str) -> str:
    """`Estimated cost: $0.025 (agent $0.008 · grading $0.018)`, or what could be priced
    and the model that couldn't; never $0 for a model without a price."""
    agent = [r["agent_cost_usd"] for r in rows]
    grading = [r["grading_cost_usd"] for r in rows]
    agent_cost = None if None in agent else sum(agent)
    grading_cost = None if None in grading else sum(grading)
    if agent_cost is not None and grading_cost is not None:
        total = usd(agent_cost + grading_cost)
        return f"Estimated cost: {total} (agent {usd(agent_cost)} · grading {usd(grading_cost)})"
    add = f"under prices: in {CONFIG_FILE_NAME}"
    if agent_cost is not None:
        missing = f"no price for the grading model {grading_model}"
        return f"Estimated cost: {usd(agent_cost)} for the agent · {missing}; add it {add}"
    if grading_cost is not None:
        return f"Estimated cost: {usd(grading_cost)} for grading · no price for the agent's model {model}; add it {add}"
    if model == grading_model:
        return f"Estimated cost: unknown (no price for {model}); add it {add}"
    return f"Estimated cost: unknown (no prices for {model} or {grading_model}); add them {add}"


def resolve_agent_name(explicit: str | None, connected_client) -> str:
    """`--agent-name` wins; otherwise the name the MCP server reported during the handshake."""
    return explicit or connected_client.server_info.name


async def run_evals(
    *,
    evals_dir: Path,
    results_path: str,
    model: ModelRef,
    max_tool_steps: int,
    tool_timeout: int,
    mcp_command: str | None,
    mcp_url: str | None,
    mcp_bearer_token: str | None,
    select: str | None,
    exclude: str | None,
    agent_name: str | None,
    target: str | None,
    ignore_tools: list[str],
    default_database: str | None,
    default_schema: str | None,
    mcp_cwd: str | None,
    mcp_env: list[str],
    graders: dict[str, ModelRef],
    prices: dict[str, dict[str, float]] | None = None,
) -> int:
    """Runs the selected evals and stores the results; returns how many fell below
    their thresholds or stopped with an error (`run` exits 1 when any did)."""
    try:
        definitions = load_evals(evals_dir)
    except ValueError as exc:
        raise RunError(str(exc)) from exc
    if not definitions:
        raise RunError(f"No evals found in {evals_dir}")

    try:
        definitions = select_evals(definitions, select=select, exclude=exclude)
    except SelectorError as exc:
        raise RunError(str(exc)) from exc
    if not definitions:
        raise RunError(nothing_selected(select, exclude))

    from .anthropic_agent_runner import MAX_TOKENS, AnthropicMCPAgentClient
    from .mcp_client import build_mcp_client, describe_connection_error

    judges = {ref.name: make_judge(ref) for ref in graders.values()}
    names = {method: ref.name for method, ref in graders.items()}
    grading_model = graders_label(names)
    run_id = str(uuid.uuid4())
    click.echo(f"Starting eval run {run_id} ({len(definitions)} eval{'' if len(definitions) == 1 else 's'})...")
    for warning in number_format_warnings(definitions):
        click.echo(f"    WARNING: {warning}")

    mcp_client = build_mcp_client(
        command=mcp_command,
        url=mcp_url,
        bearer_token=mcp_bearer_token,
        cwd=mcp_cwd,
        env_names=mcp_env,
        tool_timeout=tool_timeout,
    )
    # Deliberately split from the eval loop below: a failure *here* means
    # the MCP handshake itself never completed (wrong token, unreachable
    # server, server crashed on startup, ...) -- every eval would fail
    # identically for a reason that has nothing to do with the agent, so
    # this fails the whole run loudly instead of grading N unusable
    # results. A tool call failing *during* an eval (bad SQL, a query the
    # agent got wrong) is a different, legitimate grading failure and is
    # deliberately NOT caught here -- see eval_loop.
    try:
        connected = await mcp_client.__aenter__()
    except Exception as exc:
        raise RunError(
            "Could not establish the MCP connection -- no evals were run, nothing was graded.\n"
            f"{describe_connection_error(exc)}"
        ) from exc
    con = connect(results_path)
    try:
        agent_name = resolve_agent_name(agent_name, connected)
        click.echo(f"Evaluating agent: {agent_name}")
        tools = (await connected.list_tools()).tools
        # Instructions the server sends when it connects; Claude's clients put them in the
        # model's context, so the agent under test gets them too.
        instructions = getattr(connected, "instructions", None) or None
        provider = model.provider
        recorder = RunRecorder(con)
        recorder.start_run(
            run_id,
            agent_name=agent_name,
            target=target,
            model=model.name,
            # The raw layer's column keeps its first name. It's a label for `logs`: each eval's
            # grading call records the model it used, which is what derive.py reads.
            judge_model=grading_model,
            settings={
                "max_tool_steps": max_tool_steps,
                "tool_timeout": tool_timeout,
                # Only Claude's calls send a cap: the others count thinking in it.
                "max_tokens": None if provider in (OPENAI, GEMINI, COMPATIBLE) else MAX_TOKENS,
                "mcp": {"url": mcp_url} if mcp_url else {"command": mcp_command},
                "ignore_tools": ignore_tools,
                "default_database": default_database,
                "default_schema": default_schema,
                "server_instructions": instructions,
                # None: not sent, so the provider's default applied.
                "effort": model.effort,
                "grading_efforts": {method: ref.effort for method, ref in graders.items()},
                "grading_models": names,
                "apis": run_apis(model.name, names),
                "prices": saved_prices(model.name, names, prices),
                **saved_endpoints(model, graders),
            },
            tools_offered=tools,
        )
        # SQL that isn't a read never reaches the server (sql_guard.py).
        sql_fields = {tool: field for d in definitions for tool, field in d.sql_fields.items()}
        tool_caller = ReadOnlySQL(connected, sql_fields, ignore_tools, tool_timeout)
        if provider == OPENAI:
            # The Responses API for every OpenAI model.
            from .openai_agent_runner import OpenAIResponsesAgentClient

            agent = OpenAIResponsesAgentClient(
                tool_caller,
                model=model.name,
                tools=tools,
                max_tool_steps=max_tool_steps,
                instructions=instructions,
                cache_key=f"honest-agent-{run_id}",
                effort=model.effort,
            )
        elif provider == COMPATIBLE:
            # Chat Completions, which every OpenAI-compatible server speaks. No cache key:
            # some servers reject one.
            from .openai_agent_runner import OpenAIMCPAgentClient

            agent = OpenAIMCPAgentClient(
                tool_caller,
                model=model.model_id,
                tools=tools,
                max_tool_steps=max_tool_steps,
                instructions=instructions,
                effort=model.effort,
                client=compatible_client(model.endpoint),
                extra_body=endpoint_body(model),
            )
        elif provider == GEMINI:
            from .gemini_agent_runner import GeminiAgentClient

            agent = GeminiAgentClient(
                tool_caller,
                model=model.name,
                tools=tools,
                max_tool_steps=max_tool_steps,
                instructions=instructions,
                effort=model.effort,
            )
        else:
            agent = AnthropicMCPAgentClient(
                tool_caller,
                model=model.name,
                tools=tools,
                max_tool_steps=max_tool_steps,
                instructions=instructions,
                effort=model.effort,
            )
        shown = {method: grader_shown(ref) for method, ref in graders.items()}
        click.echo(f"Model: {with_effort(model.name, model.effort)} · grading model: {graders_label(shown)}")
        rows = await eval_loop(agent, definitions, graders, judges, run_id, recorder, con, tool_timeout)
        unpinned = unpinned_warnings(con, run_id, model, graders)
    finally:
        con.close()
        await mcp_client.__aexit__(None, None, None)

    click.echo(f"Wrote {len(rows)} result(s) to {results_path}")
    # The cost line names the grading models without a price, not all of them; one whose
    # endpoint bills each call has its cost from the response.
    unpriced = [
        ref.name
        for ref in {ref.name: ref for ref in graders.values()}.values()
        if price_for(ref.name, prices)[0] is None and not (ref.endpoint and ref.endpoint.reports_cost)
    ]
    click.echo(cost_line(rows, model.name, ", ".join(unpriced) or grading_model))
    for warning in unpinned:
        click.echo(f"WARNING: {warning}")

    failures = failing_rows(rows)
    for line in failure_summary(rows, failures):
        click.echo(line)

    click.echo(f"Run {run_id} complete. Next: `honest-agent report` / `honest-agent notify`.")
    return len(failures)
