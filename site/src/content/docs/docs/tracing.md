---
title: Send runs to a tracing backend
description: Export each eval as an OpenTelemetry trace to Langfuse, Jaeger or another backend that takes OTLP.
---

`honest-agent export --otlp` sends finished runs to a tracing backend as
[OpenTelemetry](https://opentelemetry.io/) traces. The report shows how your agent does
across runs; a tracing backend is where your team already looks at what an LLM app did,
call by call. Each eval becomes one trace:

- an `invoke_agent` span for the eval, with its verdicts,
- a `chat` span for each model call, and for the grading call, with its tokens,
- an `execute_tool` span for each tool call to the MCP server.

Every span carries the run id as `session.id`. The spans follow the OpenTelemetry
[GenAI semantic conventions](https://opentelemetry.io/docs/specs/semconv/gen-ai/), so a
backend that reads them shows them as agent, model and tool steps. The export reads what
the run recorded and calls no model, so it costs nothing to run.

We tested it with [Langfuse](https://langfuse.com/) and
[Jaeger](https://www.jaegertracing.io/) (setup in [Backends we tested](#backends-we-tested)).
Other backends that take OTLP over HTTP should work too, but we haven't tried them.

## 1. Install the otel extra

The OpenTelemetry packages come with the `otel` extra:

```bash
uv add "honest-agent[otel] @ git+https://github.com/jlcoto/the_honest_agent.git@v0.7.0#subdirectory=cli"
```

## 2. Point it at your backend

The export sends OTLP over HTTP, configured with OpenTelemetry's
[standard variables](https://opentelemetry.io/docs/specs/otel/protocol/exporter/). Put
them in `.env`, like the other secrets:

```bash
OTEL_EXPORTER_OTLP_ENDPOINT=<your backend's OTLP endpoint>
OTEL_EXPORTER_OTLP_HEADERS=<its auth header, as key=value>
```

Your backend's OTLP docs give both values. With neither set, the export sends to
`http://localhost:4318`, where a local collector or Jaeger listens. For the two backends we
tested, see [Backends we tested](#backends-we-tested).

Then decide whether the traces should hold text. By default they don't: you see each
step, its timing, tokens and errors, but not the prompts, SQL, tool results or answers you
need to see why an eval failed. To send those too, add:

```bash
OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=true
```

[What gets sent](#what-gets-sent) lists both cases.

## 3. Export

```bash
uv run honest-agent export --otlp
```

The traces carry the times the run happened, not the time you exported them. To find an
older run, set your backend's time range to include its date: a "last 24 hours" view
won't show it.

## Which runs it sends

The export remembers, in your results file, which evals each backend has and from which
run on it exports. That makes it safe to run after every `run`:

- **The first export to a backend starts from each agent's latest run.** Runs before it
  stay out. That includes agents you no longer run: their latest run goes too.
- **Every export after that sends the runs since then that the backend doesn't have
  yet.** If an export fails one day (the backend was down, a key expired), the next one
  catches up. An eval goes twice only if a send failed partway: the backend took it, but
  its answer never came back.
- **An eval goes once it's finished.** One that's still running, or whose run stopped
  partway, waits for a later export.
- **An eval the backend refuses doesn't hold back the others.** The export sends the rest,
  names the eval it couldn't send, and tries it again next time.
- **`--since 2026-10-01` moves where the exports start, for good.** An earlier date sends
  the older runs from that day on; a later date skips the runs before it. The date is
  read as midnight UTC.
- **`--run-id <run id>` sends one run**, whenever it ran, without changing where the
  exports start. It won't send a run the backend already has, unless you add `--force`.

Each backend keeps its own record: a run already sent to one backend still goes to
another. A backend is known by its URL, not by its key: if you switch to another project
that has the same URL, the export thinks that project has the runs already. Send them
with `--since <date> --force`.

:::caution
Some backends keep both copies of an eval sent twice, and count its cost and tokens twice.
Langfuse does: see [Langfuse](#langfuse). Use `--force` only with a backend that handles
it, or with one that doesn't have those evals yet.
:::

## What gets sent

By default, the traces hold the structure of each eval, its names and its numbers, but
none of its text: no prompt, answer, SQL, tool result or grading rationale. Error messages
are left out too, since a tool error can quote the SQL. A failed call still shows that it
failed, and with which error class. `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=true`
adds the text.

Your results file always keeps everything; the switch only decides what leaves it. A
model call's span holds the messages new in that call, not the whole conversation again.

Each eval's trace has:

| Span | What it carries |
| --- | --- |
| `invoke_agent <agent>` | The eval id, run id, target, category and tags; the verdicts as `gen_ai.evaluation.result` events: accuracy, and provenance when checked, each with its score, pass or fail, and threshold. An eval that stopped with an error has no verdicts and an error status. |
| `chat <model>` | Provider, model, input and output tokens, cached tokens, and why the call stopped. `honest_agent.call_kind` tells the agent's calls (`model_call`) from the grading call (`grading_call`). |
| `execute_tool <tool>` | The tool and its call id. A tool call that returned an error has an error status; one honest-agent refused because its SQL wasn't a read is marked `honest_agent.tool.refused`, one stopped by `tool_timeout` `honest_agent.tool.timed_out`. |

How a backend shows the verdicts varies: one that shows span events, like Jaeger, shows
them on the eval's span. They're always in the report.

## In CI

Run the export after `honest-agent run`, in the same job. With the results file on S3 or
another copied file, export **before** the step that uploads it: the file holds the record
of what was exported, and a file uploaded without it sends the same evals again next time.
With results in MotherDuck, the record is saved as the export runs.

The step below fits the workflow in [Run it in GitHub Actions](/docs/team/ci/). It runs when the
evals fail a threshold, since that's a run you want to see, but not when the results
download failed, like the upload step. If the backend is down, the job doesn't fail: the
step shows a warning, and the next export catches up.

```yaml
      - name: Run evals
        run: honest-agent run --target "$HONEST_AGENT_TARGET"
      - name: Send the run to your tracing backend
        if: always() && steps.download.outcome == 'success' && hashFiles('honest_agent_results/results.duckdb') != ''
        continue-on-error: true
        env:
          OTEL_EXPORTER_OTLP_ENDPOINT: ${{ secrets.OTEL_EXPORTER_OTLP_ENDPOINT }}
          OTEL_EXPORTER_OTLP_HEADERS: ${{ secrets.OTEL_EXPORTER_OTLP_HEADERS }}
        run: honest-agent export --otlp
      # then upload the results file, as before
```

Install with the `otel` extra in that job:
`uv tool install "honest-agent[otel] @ git+https://github.com/jlcoto/the_honest_agent.git@v0.7.0#subdirectory=cli"`.

## Backends we tested

### Langfuse

We tested Langfuse Cloud, EU region. Create a key pair in your Langfuse project
(**Settings → API Keys**), and encode it:

```bash
echo -n "pk-lf-...:sk-lf-..." | base64
```

```bash
OTEL_EXPORTER_OTLP_ENDPOINT=https://cloud.langfuse.com/api/public/otel
OTEL_EXPORTER_OTLP_HEADERS=Authorization=Basic%20<the base64 output>,x-langfuse-ingestion-version=4
```

- Write the space after `Basic` as `%20`: the variable's values are URL-encoded.
- Keep `x-langfuse-ingestion-version=4`. Without it, Langfuse can take up to 10 minutes to
  show the traces.
- For another region or a self-hosted Langfuse, use its URL: see Langfuse's
  [OpenTelemetry docs](https://langfuse.com/integrations/native/opentelemetry).

**What you see.** Langfuse shows the eval as an agent, each model call as a generation
with its cost (for models Langfuse has prices for), and each tool call as a tool, with the
eval's prompt and answer as the trace's input and output when content is on. It records
the run id as the trace's session, so you can filter a run's evals by session. It doesn't
turn the `gen_ai.evaluation.result` events into scores: the verdicts don't show in
Langfuse at all.

**Don't send the same evals twice.** Langfuse keeps both copies: the trace view shows each
step once, but its dashboards count the cost, tokens and observations twice. The only fix
is to [delete the traces](https://langfuse.com/docs/administration/data-deletion) and
export them again.

**Switching projects.** Every Langfuse Cloud project in a region has the same URL, so
after you switch the keys to another project, the export thinks it has the runs already.
Send them with `--since <date> --force`.

**Old runs.** Langfuse shows only the data inside your plan's
[data access window](https://langfuse.com/faq/all/data-access-vs-data-retention): 30 days
on the free Hobby plan. A run older than that is accepted, and the export reports it as
sent, but it doesn't show in Langfuse. Langfuse still stores it, and shows it after an
upgrade to a plan with a longer window. Keep that in mind before a `--since` backfill.

### Jaeger, on your machine

To try it locally, run Jaeger with Docker:

```bash
docker run -d --rm --name jaeger -p 16686:16686 -p 4318:4318 jaegertracing/jaeger:latest
```

With no `OTEL_EXPORTER_OTLP_ENDPOINT` set, the export sends to `http://localhost:4318`,
where Jaeger listens. Its UI is at http://localhost:16686, and it shows the verdicts as
events on the eval's span. `docker stop jaeger` stops it and removes it.
