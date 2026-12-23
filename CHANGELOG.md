# Changelog

honest-agent is in alpha: a minor version (0.1 -> 0.2) can break things, and
its notes start with what changed and what to do. A patch version (0.1.0 ->
0.1.1) only fixes bugs.

## Unreleased

- **`honest-agent export --otlp` sends runs to a tracing backend** as OpenTelemetry
  traces, over OTLP/HTTP to the backend set by the standard `OTEL_EXPORTER_OTLP_*`
  variables. Tested with Langfuse and Jaeger. Each eval is one trace: an `invoke_agent`
  span with the verdicts as `gen_ai.evaluation.result` events, a `chat` span per model and
  grading call, an `execute_tool` span per tool call, at the times the run recorded them;
  the run id is the `session.id`. Prompts, answers, SQL and tool results are only sent with
  `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=true`. The first export to a backend
  starts from each agent's latest run, and each export after it sends what that backend
  doesn't have yet, so it can run after every `run`; `--since` and `--run-id` reach older
  runs. It needs the new `otel` extra (`honest-agent[otel]`). See
  [Send runs to a tracing backend](https://thehonestagent.dev/docs/tracing/).

## v0.7.0 (alpha) — 2026-12-14

- **Breaking: effort is set on the model now.** The config file's `effort` and
  `grading_effort` keys stop `run` with the lines to write instead: the model's long form,
  `model: {id: claude-haiku-5-5, effort: medium}`, and the same for `grading_model` (or for
  each method's model). `--effort`, `--grading-effort` and their environment variables
  work as before. A target's `model` replaces the top-level one whole, effort included.
- **honest-agent now needs Python 3.11 or later** (was 3.10, which is past its end of
  life). On 3.10, install fails: run it on a newer Python (`uv` installs one for you).
  Google's SDK is now always installed, so a Gemini judge works on every supported Python.
- **With more than one model provider's key set (ANTHROPIC_API_KEY, OPENAI_API_KEY,
  GEMINI_API_KEY) and no model chosen, `run` now stops** instead of picking Claude. Choose the agent with `--model`, `HONEST_AGENT_MODEL`
  or `model:` in `honest_agent_config.yml`; `debug` fails its Config check the same way.
  Setups with one key, or with a model set (`init --example` writes one), are unchanged.
- **A model name honest-agent doesn't recognise stops `run`**, and fails `debug`'s Config
  check. Such a name used to go to Anthropic, so a typo, or a model from a provider
  honest-agent doesn't support, failed only at the first call. Supported names start with
  `claude-`, `gemini-`, `gpt-`, `chatgpt-`, `o1`, `o3`, `o4`, `jev-` or `decision:`, or
  name a model on an endpoint: `openrouter:<model id>`, or `<endpoint>:<model id>` for one
  declared under `endpoints:`.
- **An eval that hits the step limit isn't graded any more.** The agent gave no answer,
  so the grading model was paid to grade honest-agent's own error text. It now fails as
  "Not graded: the agent ran out of steps without a final answer" with no grading call.
  `rebuild` scores older runs' step-limit evals the same way; the grading call they made
  still counts in their cost.
- **Gemini models can be the agent and the grading model** (with `GEMINI_API_KEY` or
  `GOOGLE_API_KEY`), on Google's Interactions API with nothing stored at Google. The
  agent's tools are the MCP server's, run by honest-agent like Claude's and GPT's, so the
  read-only check, `tool_timeout` and the trace all apply. With only a Google key,
  `gemini-3.8-flash` runs the agent and `gemini-4-hydrogen` grades it; `init` offers
  Google too (`--model-provider google`). Built-in prices for Gemini 4 (Carbon, Neon,
  Hydrogen) and Gemini 3.8 and 3.6 Flash. A key without billing works, but was very slow
  in our tests.
- **Models on OpenAI-compatible endpoints can be the agent and the grading model:**
  `openrouter:<model id>` with `OPENROUTER_API_KEY`, or a server you declare under
  `endpoints:` (`base_url`, `api_key_env`) as `<endpoint>:<model id>`. They run on Chat
  Completions. OpenRouter's billed cost is read from each response; other endpoints are
  priced from `prices:` or left unpriced. Each call records the host that served it, and
  `run` warns when an OpenRouter model wasn't pinned to one. Such a model has no default
  grading model, and the same-model and less-capable-judge warnings don't cover it. See
  [Bring your own model](https://thehonestagent.dev/docs/bring-your-own-model/).
- **Costs say "Cost" now, not "Est. cost", and the (i) opens on click** with a short note
  and a link to [What a run costs](https://thehonestagent.dev/docs/running-evals/#what-a-run-costs):
  a model on OpenRouter costs what OpenRouter billed, any other model is estimated. `run`
  prints `Cost:` instead of `Estimated cost:`. A result page names the OpenRouter host
  that served each call, in the Trace and on the Grading card.

## v0.6.0 (alpha) — 2026-12-02

- **`grading_effort` now defaults to `low` for a grading model you choose too**, not only
  for the default one, and for both methods. Before, naming any grading model, even only
  the `llm_judge` one, sent no effort, so the provider's default applied: earlier runs
  with a named grading model were graded at that default. Models that take no effort
  setting still get none, and each result records the effort its grading call sent.
- **The default grading model for OpenAI agents is now `gpt-6.2-sol`** (was `gpt-6.1-sol`),
  OpenAI's newer Sol at the same price. Runs graded by the default may score a little
  differently from earlier ones: to compare with those, set `grading_model: gpt-6.1-sol`.
- **OpenAI's GPT-5.6 and GPT-6 models can be the agent.** honest-agent now talks to OpenAI
  through the Responses API, for the agent and for the grading model. Before, it used
  Chat Completions, where models that think by default, or are given an `effort`, can't
  call tools: `run` stopped before the first call for a GPT-6 agent, and GPT-5.6 agents
  failed on their first call. GPT-5.4 with an `effort` set works now too. Nothing is stored at OpenAI between an eval's steps
  (`store: false`): each step sends the conversation so far. Without `effort`, nothing is
  sent and the model's own default applies, as before; `gpt-5.4-mini` still runs without
  reasoning. Past runs read and rebuild as before: their OpenAI calls stay `openai` in
  `raw.events`, and new ones are `openai_responses`.
- **Each run records the API of its agent and grading models** in `raw.runs.settings`
  (`apis`), for every provider, since the same OpenAI model went to Chat Completions
  before this release and to the Responses API after.
- **A decision model can judge `llm_judge` evals.** TypeSafe's Jev (`jev-1.14.0`), OpenAI's
  Decisions API (`decision:gpt-6-luna`) and Google's Gemini Decisions (`gemini-decision-1`)
  answer one yes/no question, whether the answer is correct, with a probability. The eval
  passes when that probability reaches its `min_score`: `accuracy_score` is 1 or 0, and
  the probability is in the new `accuracy_confidence` column. They give no reason, and
  can't grade `extract_match`, so they're set for `llm_judge` only
  (`grading_model: {llm_judge: jev-1.14.0}`); `run` stops if one would grade both methods.
  Each needs its provider's API key; Gemini also needs Python 3.11.
- **`grading_model` can name one model per method** in the config file:
  `grading_model: {extract_match: ..., llm_judge: ...}`. A method left out gets the
  default. A single model, and `--grading-model`, still set both, so existing configs
  grade as before.
- **Each result records the model that graded it**, read from its own grading call, so a
  run with two grading models labels and prices every result right.
- **Prices are checked as of 2026-12-02.** `gpt-5.6-sol` now costs $5 input and $30 output
  per million tokens (was $4 and $20), $10 and $45 above 272k. New: `claude-fable-5-2`,
  `gpt-6.2-sol` and `gpt-6.2-astra`. Past runs keep the prices they ran with.
- `openai` is now `>=3.27`, for its Decisions API.

## v0.5.0 (alpha) — 2026-11-07

- **An eval that errors no longer stops the run.** When a provider call fails (overloaded,
  rate-limited, a wrong API key) or the MCP connection drops during an eval, `run` prints
  `ERROR` with the reason on that eval's line and goes on to the next one. Before, the run
  stopped there and the remaining evals never ran. The errored eval is stored as a result
  without scores: the new `status` column in `results` says `graded` or `error`, and its
  `accuracy_rationale` holds the reason. At the end, `run` lists the errored evals before
  those below threshold, and exits 1 when there is any of either.
- **Errors are left out of the scores, not counted as 0.** An outage says nothing about
  the agent, so the report's averages, Model comparison and Scores over time use graded
  evals only. Errored evals show in Below threshold with an Error badge and their reason,
  their result page says why the eval stopped, and their heatmap cell is grey. Passed
  thresholds counts graded evals, with the errors named under it.
- **The report leads with how many evals passed.** The Overview's cards are now Passed,
  Passed accuracy and Passed provenance: the count, its change in evals since the last
  run, and the percentage. A fourth card, Est. cost, shows the run's cost and its
  change; it was a line under the title before. The Combined score is gone everywhere: it averaged accuracy
  with provenance, which is often 100%, so it read far higher than the share of evals the
  agent got right. The heatmaps open on Accuracy, and their bottom row is now Passed,
  coloured by the run's pass rate. Model comparison counts passes too, and its
  differences from the baseline are in evals. Passed provenance and the Provenance tab's
  Passed row count only evals that expect sources.
- **A tool call that takes longer than 120 seconds is stopped,** and the agent gets an
  error result saying so, so it can try a lighter query or answer. Before, a server that
  never answered could hang the run for good (six hours in GitHub Actions). Change it with
  `tool_timeout`, at the top level or on a target, or `--tool-timeout`; the run records it.
- **A tool call stopped by `tool_timeout` is named under its eval's line** in `run`'s
  output, so a fail caused by a slow warehouse doesn't look like a wrong answer. The eval
  is still graded: a slow query can be the agent's own doing.
- **`notify` alerts on errored evals too,** with the reason in place of the scores, so a
  run that broke halfway reaches Slack. Before, a run that stopped early could send
  nothing.
- **`rebuild` now re-derives evals that stopped with an error,** as error results; it
  used to skip them. Run `honest-agent rebuild` once to add the evals that stopped earlier
  runs to your report.
- **Databricks: Genie One and Databricks SQL.** `init --server databricks_genie` or
  `--server databricks_sql` sets up a target for Databricks' own MCP servers; Genie
  One's gets `max_tool_steps: 30`, since the agent polls until Genie answers. A new guide,
  [Connect to Databricks](https://thehonestagent.dev/docs/connect/databricks/), covers the
  service principal, its token, and what to know about Genie One (routing to Genie Agents,
  its memory of past conversations).
- **Provenance reads SQL from markdown replies:** when a tool's reply has no SQL field,
  the queries in its ```sql blocks count, once each, as SQL the tool ran (Genie One shows
  its SQL that way). When Genie One routes a question to a Genie Agent, its reply has no
  SQL, so those answers have no provenance.
- **Provenance reads Databricks SQL,** with its backtick-quoted names
  (`` `catalog`.`schema`.`table` ``).
- **Fixed: a remote server with a bearer token cut off any tool call slower than 5
  seconds** and dropped the connection, so every later call in the run failed. It now gets
  the same limits as a server without a token.

## v0.4.0 (alpha) — 2026-10-28

- **A stronger default grading model, never the agent's own.** Without `grading_model`,
  grading used the agent's model, so an agent graded its own answers. Now the default is
  a stronger model from the agent's provider, at low effort: `claude-sonnet-5-5` for
  Anthropic agents, `gpt-6.1-sol` for OpenAI ones. Grades can change for runs that relied on
  the old default; set `grading_model` to keep grading with the same model as before.
  `run` and `debug` warn when the grading model is the agent's own model, or a lower
  tier of the same provider (Haiku below Sonnet below Opus, Luna below Sol below Astra).
- **OpenAI's GPT-6 models can't be the agent yet:** on Chat Completions, the OpenAI API
  honest-agent uses, they can't think and call tools in one request, so `run` and
  `debug` stop with a message before any call. They can grade (`gpt-6.1-sol` is the
  default OpenAI grading model). The default OpenAI agent stays `gpt-5.4-mini`.
- **`run` estimates what the run cost:** a line after the results are written, such as
  `Estimated cost: $0.025 (agent $0.008 · grading $0.018)`. It's token counts × the
  providers' published prices, from a table that ships with each release, so the
  provider's bill is the real figure. Each result stores its estimate in the new
  `agent_cost_usd` and `grading_cost_usd` columns, at the prices of the day it ran. A
  model with no price is named instead of counted as $0; add it under the new `prices:`
  key in `honest_agent_config.yml`, which can also override a built-in price. `debug`
  shows where each model's price comes from. Results from earlier runs have no cost.
- **The report shows what runs cost:** the latest run's cost under the Overview's title,
  an Est. cost column in Model comparison (the run's cost, and per eval), and on a
  result page the eval's cost (in place of the Agent tokens card), with its tokens under
  it, the agent's and the grading's together. The Trace and Grading cards show their own
  part on the right of their first line: tokens, cost and time. Each Trace step shows its
  cost too. Run `honest-agent rebuild` to add each step's cost to results from runs that
  already stored a cost; earlier results show none.
- **Heatmap tooltips show what it cost and stay on screen:** hover a cell in the Overview
  or Model comparison for the eval's cost in that run; a category row shows its evals
  together, and the Overall row the whole run. They no longer name the colour's band
  ("Wrong", "Mostly right"), which the score and the colour already show; an empty cell
  still says "No run". Tooltips on the last columns are no longer
  cut off on a tablet or phone (#71), and a long badge, such as a long grading model name,
  ends in "…" instead of pushing the page sideways on a phone (#72).
- **The report formats agents' answers:** answers written in markdown show as intended,
  with tables, lists, bold and code, instead of one run-on line. The Trace's final answer
  has "Show the raw text" for the text as the agent sent it. Display only: grading and
  stored results keep the raw text.
- **The report formats the agent's SQL:** a long query sent on one line is laid out over
  several lines, with its keywords coloured, in the SQL calls card and the Trace. Only the
  spacing changes: the words and their case stay as the agent sent them, and a query
  already written over several lines keeps its own. A copy button copies a query exactly as
  sent. On a phone, an opened query now takes the card's whole width and scrolls inside
  its box instead of being cut off.
- **A provider rejecting a call stops the run with one line,** such as
  `The run stopped: OpenAI rejected a model call (HTTP 401): Incorrect API key provided…`,
  instead of a Python traceback. The evals before it are stored.
- **`effort` and `grading_effort`:** how much the agent's and the grading model think
  (`low`, `medium` or `high`), in the config file or with `--effort` and
  `--grading-effort`. Without `effort`, none is sent, as before. Both are stored with
  each result (`effort` and `grading_effort` columns), and the report shows a model run
  at an effort as its own model, such as `claude-haiku-5-5 · high`. Run
  `honest-agent rebuild` to add the columns to older results (empty there).
- **`run` shows its progress like dbt:** one line per eval as it finishes, with its
  position, PASS or FAIL against its thresholds, its scores and how long it took, as in
  `[2/16] revenue_q4 ... FAIL  accuracy 0.00 · provenance 1.00  [14.9s]`. The line no
  longer shows the eval's prompt. In a terminal, a progress bar on the bottom line names
  the eval running and its time; CI logs, pipes and files get only the lines.

## v0.3.1 (alpha) — 2026-10-24

- **The Docker image is built for arm64 too** (`linux/amd64` and `linux/arm64`). The
  0.3.0 image is amd64 only; on Apple Silicon it needs `--platform linux/amd64`.

## v0.3.0 (alpha) — 2026-10-24

- **The default Claude model is now `claude-haiku-5-5`** (was `claude-haiku-4-5`),
  for the agent and the grading model when `--model` isn't set. It's 10x cheaper
  for prompts under 100k tokens. Runs that relied on the default now use another
  model, so their results can differ: set `model: claude-haiku-4-5` in
  `honest_agent_config.yml` to keep the old one.
- **A Docker image,** `ghcr.io/jlcoto/honest-agent:<version>`, for scheduled runs outside
  GitHub Actions (GitLab CI, Airflow, Kubernetes, ECS). It has honest-agent and uv, runs
  as a normal user, and is published on each release tag. See "Run it in a container" in
  the team docs.

## v0.2.0 (alpha) — 2026-10-21

- **The agent gets the MCP server's instructions.** Servers can send instructions when a
  client connects (MotherDuck's describe DuckDB's SQL and how to explore the catalog), and
  Claude's own clients put them in the model's context. honest-agent now sends them as the
  system prompt and stores them in the run's settings. Results can change for servers that
  send instructions: compare runs from before and after with that in mind.
- **Prompt caching.** The tools and the server's instructions are cached: with Claude, a
  cache breakpoint after them (reads cost a tenth of the input price); with OpenAI, a
  `prompt_cache_key` per run. Answers don't change, only the cost.
- **Cache tokens in results:** `agent_cache_read_tokens` and `agent_cache_write_tokens`.
  `agent_input_tokens` keeps counting every input token, cached or not. Run
  `honest-agent rebuild` to fill the new columns for older runs (0 there).

## v0.1.0 (alpha) — 2026-10-15

The first release for testers. Install it from the tag (see the README).
Documentation: https://thehonestagent.dev/docs/, with a demo report at
https://thehonestagent.dev/report/.

**What it does:** asks your analytics AI agent known questions through its
MCP server and checks each answer for **accuracy** (is it right?) and
**provenance** (did its SQL read the sources it should?).

- **Commands:** `init` (starter files, `--example` for a demo project that
  needs only a model API key), `debug` (checks the setup without calling a
  model), `ls`, `run`, `report`, `serve`, `logs`, `notify` (Slack) and
  `rebuild`.
- **Models:** Anthropic (Claude) or OpenAI, for the agent and the grading model.
- **Grading:** `contains`, `extract_match` (one number or value, with an
  optional tolerance) and `llm_judge`; per-eval thresholds for accuracy and
  provenance.
- **Selecting evals:** `--select` / `--exclude` by id, `tag:` or `category:`,
  like dbt.
- **Results:** a local DuckDB file or a MotherDuck database, with every model
  and tool call kept, so `logs` and `rebuild` work after the fact.
- **CI:** `run` exits 1 when any eval falls below its threshold.
  [Running it for a team](https://thehonestagent.dev/docs/team/) has recipes
  for GitHub Actions, shared results and hosting the report behind a sign-in.
- **Setup skill:** `init` can add a skill that helps a coding agent (Claude
  Code, Codex, Cursor and others) set up the project and write the first
  evals with you.
- **Safety:** only read-only SQL (`select`, `show`, `describe`, `use`) reaches
  the agent's MCP server; anything else is refused.

**Known limits:**

- No migrations yet: a results file from a later version may need a manual
  step, which its notes will explain.
- Provenance only sees SQL: an agent that reads data through structured,
  non-SQL tools can't have its sources checked.
- Each eval is one fresh question: no multi-turn conversations, and not the
  exact behaviour of a user's chat client (its own instructions and history).
- MCP servers are reached by URL with a bearer token, or started with a local
  command. Servers that only allow signing in through a browser (OAuth) aren't
  supported yet.
- Install from git only; not on PyPI yet.
