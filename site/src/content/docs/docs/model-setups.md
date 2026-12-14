---
title: Model setups
description: The agent and grading model combinations honest-agent supports, what each defaults to, and how each looks in the config file.
---

The agent and the grading model can come from the same provider, from different ones, or
from an OpenAI-compatible endpoint. Each setup below shows the config it needs and the keys
it reads from `.env`. The rules behind them (naming, effort, precedence) are in
[Models](/docs/connect/#models).

## What you get by default

With no `grading_model`, the grading model follows the agent:

| Agent | Key | Default grading model | Cost from |
|---|---|---|---|
| Claude | `ANTHROPIC_API_KEY` | `claude-sonnet-5-5`, at low effort | built-in prices |
| GPT | `OPENAI_API_KEY` | `gpt-6.2-sol`, at low effort | built-in prices |
| Gemini | `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) | `gemini-4-hydrogen`, at low effort | built-in prices |
| `openrouter:<model id>` | `OPENROUTER_API_KEY` | none: set one, or `run` stops | billed by OpenRouter |
| `<endpoint>:<model id>` | the endpoint's `api_key_env`, if it has one | none: set one, or `run` stops | `prices:`, else unpriced |

A grading model from another provider or endpoint needs its own key too. Any grading model
gets low effort unless you set one, except decision models, models that take no effort
and models on endpoints other than OpenRouter. How each cost is counted:
[What a run costs](/docs/running-evals/#what-a-run-costs).

## Checking which models run

When in doubt, `honest-agent debug` prints the models a run would use, without calling
any of them. Give it the same `--target` and model flags as `run`:

```bash
honest-agent debug --target sales-agent
```

```
Variables      OK       ANTHROPIC_API_KEY set; model claude-haiku-5-5 (low effort), grading model claude-sonnet-5-5 (medium effort)
```

It names the agent and the grading model (one per method when they differ), each one's
effort, the keys they need, where each price comes from, and each endpoint with its
`request`. A model's own `request`, such as a pin, isn't shown.

## One provider

**Defaults only.** No `model` at all: honest-agent picks the agent from the one key it
finds, and the grading model from the table above. With keys for more than one provider
in `.env`, it doesn't pick: name the agent with `--model` or `model:`.

```yaml
# nothing to set: ANTHROPIC_API_KEY alone runs claude-haiku-5-5, graded by claude-sonnet-5-5
```

**Your own models, with effort.** The long form `{id, effort}` sets how much each model
thinks. A grading model's effort replaces the default `low`.

```yaml
model:
  id: claude-haiku-5-5
  effort: low
grading_model:
  id: claude-sonnet-5-5
  effort: medium
```

**A different model per target.** A target's `model` replaces the top-level one whole,
effort included. Each target gets the default grading model for its own agent, so this
needs both keys:

```yaml
model: claude-haiku-5-5            # the claude target uses this
targets:
  claude:
    # mcp_command, evals_dir, ...
  openai:
    # mcp_command, evals_dir, ...
    model: gpt-5.4-mini            # graded by gpt-6.2-sol
```

## Mixing providers

**A grading model from another provider.** Needs both providers' keys:

```yaml
model: claude-haiku-5-5
grading_model: gemini-4-hydrogen   # ANTHROPIC_API_KEY and GEMINI_API_KEY
```

**A grading model per method.** Each method takes a name or the long form. A method you
leave out gets the default. A decision model can only judge `llm_judge`
([Using a decision model as the judge](/docs/writing-evals/#using-a-decision-model-as-the-judge)):

```yaml
model: gemini-3.8-flash
grading_model:
  llm_judge: jev-1.14.0            # extract_match gets gemini-4-hydrogen
```

## OpenRouter

Set `OPENROUTER_API_KEY`. Pinning, cost and where your data goes are in
[Bring your own model](/docs/bring-your-own-model/).

**OpenRouter agent, direct grading model.** There's no default grading model for a model
on an endpoint, so name one:

```yaml
model: openrouter:qwen/qwen4-35b-a3b
grading_model: claude-sonnet-5-5   # OPENROUTER_API_KEY and ANTHROPIC_API_KEY
```

**Both on OpenRouter.** One key for both:

```yaml
model: openrouter:qwen/qwen4-35b-a3b
grading_model: openrouter:deepseek/deepseek-v4.1-flash
```

**The agent pinned to one host.** The model's `request` is sent with each of its calls
only, so the grading model stays unpinned (and `run` warns about it):

```yaml
model:
  id: openrouter:qwen/qwen4-35b-a3b
  request: {provider: {order: [deepinfra], allow_fallbacks: false}}
grading_model: openrouter:deepseek/deepseek-v4.1-flash
```

**Zero data retention for every model on OpenRouter.** Settings on the `openrouter`
endpoint apply to all its models; a model's own `request` is merged on top, so a pin and
ZDR combine:

```yaml
model:
  id: openrouter:qwen/qwen4-35b-a3b
  request: {provider: {order: [deepinfra], allow_fallbacks: false}}
grading_model: openrouter:deepseek/deepseek-v4.1-flash
endpoints:
  openrouter:
    request: {provider: {zdr: true}}
```

**The same model on two hosts.** Two targets that differ only in the pin; each run records
the host that served it, so a gap in scores comes from the host:

```yaml
grading_model: claude-sonnet-5-5
targets:
  deepinfra:
    # mcp_command, evals_dir, ...
    model:
      id: openrouter:qwen/qwen4-35b-a3b
      request: {provider: {order: [deepinfra], allow_fallbacks: false}}
  modal:
    # mcp_command, evals_dir, ...
    model:
      id: openrouter:qwen/qwen4-35b-a3b
      request: {provider: {order: [modal], allow_fallbacks: false}}
```

Then `honest-agent run -t deepinfra` and `honest-agent run -t modal`.

## Your own server

Declare it under `endpoints:` and name its models `<endpoint>:<model id>`. Without a
`prices:` entry, its cost shows as unpriced. More in
[Another server](/docs/bring-your-own-model/#another-server).

```yaml
model: local:qwen3-coder
grading_model: claude-sonnet-5-5
endpoints:
  local:
    base_url: http://localhost:11434/v1
prices:
  "local:qwen3-coder": {input: 0, output: 0}
```
