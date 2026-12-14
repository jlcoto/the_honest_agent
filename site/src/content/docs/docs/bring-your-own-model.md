---
title: Bring your own model
description: Run a model behind OpenRouter or another OpenAI-compatible endpoint as the agent or the grading model.
---

Besides Claude, GPT and Gemini, honest-agent can run any model behind an OpenAI-compatible
endpoint, as the agent, the grading model, or both. A model on an endpoint is written
`<endpoint>:<model id>`. OpenRouter is built in; any other server is declared in
`honest_agent_config.yml`. [Model setups](/docs/model-setups/) shows each combination's
config in one place.

## OpenRouter

Set `OPENROUTER_API_KEY` in `.env`, then name the model with the `openrouter:` prefix and
the id OpenRouter lists:

```yaml
model: openrouter:qwen/qwen3-coder
grading_model: claude-sonnet-5-5
```

- **There's no default grading model** for a model on an endpoint: set `grading_model`
  (or `--grading-model`). It can be on an endpoint too.
- **Cost** is the billed cost OpenRouter reports on each response
  ([usage accounting](https://openrouter.ai/docs/use-cases/usage-accounting)), so no
  `prices:` entry is needed. See [What a run costs](/docs/running-evals/#what-a-run-costs).
- **Tools and the grading schema are required.** Every call asks OpenRouter to use only
  hosts that support the request's parameters (`provider.require_parameters`), so the
  tools and the grading model's JSON schema are never dropped silently
  ([provider routing](https://openrouter.ai/docs/features/provider-routing)). A grading
  model whose endpoint rejects the schema stops the run.
- **Free models** (`:free`) are capped at 50 requests a day on an account with less than
  $10 of credits ([limits](https://openrouter.ai/docs/api/reference/limits)): too few for
  a real run.

### Pinning the host

OpenRouter can send the same model id to different hosts between calls, and hosts can
differ in quantization and limits. Each call records the host that served it, and `run`
warns at the end when a model wasn't pinned, naming the hosts it ran on. To pin one, use
the model's long form and its `request`, which is sent with every call:

```yaml
model:
  id: openrouter:qwen/qwen3-coder
  request:
    provider: {order: [deepinfra], allow_fallbacks: false}
```

### Where your data goes

Evals send query results to the model, and so to whichever host serves it. OpenRouter
labels each host by how it handles data, and can keep a request to hosts that keep
nothing ([ZDR](https://openrouter.ai/docs/features/zdr)). Settings for every model on an
endpoint go under `endpoints:`:

```yaml
endpoints:
  openrouter:
    request:
      provider: {zdr: true}
```

`debug` shows the endpoint's `request` as written, so you can check it before a run.

## Another server

Declare it under `endpoints:` with its URL and, if it needs one, the variable that holds
its key. honest-agent sends it no OpenAI key, organization or project from your
environment, only this one.

```yaml
model: local:qwen3-coder
grading_model: claude-sonnet-5-5
endpoints:
  local:
    base_url: http://localhost:11434/v1
    api_key_env: LOCAL_API_KEY   # optional; names the variable, never the key
prices:
  "local:qwen3-coder": {input: 0, output: 0}
```

honest-agent talks to it on Chat Completions with tool calling, and asks a grading model
for JSON that follows a schema. Servers differ in how much of that they support: check
your server's docs (for example [Ollama](https://docs.ollama.com/api/openai-compatibility)
or [vLLM](https://docs.vllm.ai/en/latest/features/tool_calling.html)). These servers
haven't been tested with honest-agent yet.

- **Cost** comes from `prices:`, keyed by the full name in quotes. Without an entry, the
  run and the report show the model as unpriced, never as $0. For a local server you can
  set it to 0. See [What a run costs](/docs/running-evals/#what-a-run-costs).
- **Effort** is sent as `reasoning_effort`, which the server may ignore; `run` warns once
  when it's set. A grading model here gets no effort by default.
- `debug` names each endpoint, and warns when one is plain `http://` to another machine.

## The long form

A model is a name or `{id, effort, request}`, for `model`, `grading_model` or each
method's grading model. `request` is merged on top of its endpoint's. A target's `model`
replaces the top-level one whole, so a pin or an effort set at the top level doesn't
carry over: write it again in the target. `--model` and `--grading-model` take a name and
replace the whole model too.

## Limits

- **A weak tool caller looks like a weak agent.** A model that writes a broken tool call
  gets an error back and can try again; one that never calls a tool fails its evals.
  That's a real result about the model.
- **The grading warnings don't cover endpoint models.** `run` warns when the agent grades
  itself or a less capable model grades it, by name. It can't tell that
  `openrouter:anthropic/claude-sonnet-5.5` is the same model as `claude-sonnet-5-5`.
