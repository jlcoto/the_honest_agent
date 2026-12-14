---
title: The report
description: Build the report, open it, and read what each page shows.
---

The report is a small website built from your results. It has three pages: the
**Overview** of one agent and model, **Model comparison**, and a page for each **result**.

## Build it and open it

```bash
uv run honest-agent report    # writes the report to honest_agent_report/
uv run honest-agent serve     # opens it in your browser (Ctrl+C to stop)
```

- `report` includes the results from the 30 days before your latest run. To go further
  back, pass any number of days with `--days`, e.g. `--days 90` or `--days 365`. Results outside the window
  stay in the results store; they're just left out of the report.
- `serve` publishes the report at `http://127.0.0.1:8000/` and opens your browser.
  `--port` picks another port, and `--no-open-browser` skips opening it.
- `--out <folder>` writes or serves another folder. `report` only writes into a new or
  empty folder, or one it wrote before, because it clears the old files there.

:::caution[A longer window makes a heavier report]
The report puts everything in its window into one data file, including every agent
conversation and tool result, and your browser loads it all when the report opens. Many
runs over a long window make that file large and the report slow to open.
:::

The report folder is a static website: it works on any static host. To share it with
your team, see [Running it for a team](/docs/team/).

## How scores are shown

Every score is from 0% to 100%, and coloured by how close it is to right:

| Colour | Score |
|---|---|
| Green | 95% or more |
| Yellow | 75% to 95% |
| Orange | 40% to 75% |
| Red | below 40% |

A colour is about the score, not the threshold: an eval passes or fails by its own
`min_score` values.

## How passes are counted

An eval **passes** when it meets its accuracy `min_score` and its provenance `min_score`,
the same rule `run` and `notify` use. An eval that expects no sources has no provenance
check, so it passes on accuracy alone. The report leads with these counts:

- **Passed:** evals that passed both checks.
- **Passed accuracy:** evals that met their accuracy `min_score`.
- **Passed provenance:** evals that met their provenance `min_score`, out of the evals
  that expect sources.

Evals that stopped with an error (a provider or MCP failure) have no scores, so they're
left out of every count and named apart: "2 stopped with an error".

## How costs are shown

Each page shows what the runs cost, as stored with each result. A model on OpenRouter
costs what OpenRouter billed for each call. Any other model's cost is estimated, as token
counts × its price: your [`prices:`](/docs/running-evals/#your-own-prices) entry for the
model if it has one, else the table built into honest-agent, checked against the
providers' pricing pages at each release. The run saves the prices it used, so its cost
doesn't change later. A run can be partly each: an OpenRouter agent with a
Claude grading model, say. Click the (i) next to a cost for a short note and a link to
[What a run costs](/docs/running-evals/#what-a-run-costs), which has the details. A run
with a model that has no price, or from before honest-agent stored costs, shows no cost or
"Not recorded".

For calls through OpenRouter, a result page also names the host that served them, since
OpenRouter can send one model to different hosts: see [A result](#a-result).

## Overview

![The Overview page: score cards, a heatmap of scores by run, and the evals below threshold](/assets/review-overview.webp)

The Overview shows one agent and one model. Pick them, and the dates, at the top right.
Under the title: when the latest run was.

- **The cards** show the latest run's Passed, Passed accuracy and Passed provenance
  (see [How passes are counted](#how-passes-are-counted)): the count, the change in
  evals since the previous run, the percentage, and a small trend of the percentage.
  Hover the (i) next to Passed for the rule. **Cost** is what the latest run cost,
  its change since the previous run, and a small trend.
- **Scores by eval run** has one row per eval, grouped by category, and one column per run.
  Switch between Accuracy and Provenance at the top right. Hover a cell for its score and
  what it cost: one eval in that run, or a category's evals together, with how many of
  them passed that check. The **Overall** column averages every run, and shows how many
  runs an eval passed in. The **Passed** row at the bottom is coloured
  by the run's pass rate for that check; hover it for the count. A grey cell is an eval
  that wasn't in that run, or stopped with an error. Click a cell to open
  [that result](#a-result).
- **Below threshold** lists the latest run's failing evals: their scores, what was
  expected and what the agent said, and which check failed. An eval that stopped with an
  error is listed with an Error badge and the reason in place of the answer. Export it as CSV with the
  button at the top right.

## Model comparison

![The Model comparison page: results by model, a heatmap by model, and scores over time](/assets/review-compare.webp)

Model comparison shows how different models do as the same agent. The baseline is the
model of the agent's most recent run; the others show their difference from it, in
evals passed, on the evals both ran.

- **Results by model** shows each model's latest run in the date range. Pick another run
  from its menu. **Cost** is what that run cost, with what that comes to per eval
  under it. Passed, Passed accuracy and Passed provenance are counted as on the Overview.
- **Scores by model** has one column per model, with the same Accuracy and Provenance
  tabs and Passed row as the Overview. Grey cells are evals that weren't in that
  model's run, or that stopped with an error. Hovering a cell shows what it cost in that run, as in the Overview.
- **Scores over time** has one row per model, with a point for its last run each day:
  its average accuracy or provenance score. Hover a point for how many evals passed.

To compare models, run the same evals with each one:
`honest-agent run --model gpt-5.4-mini`. Keep the same `--grading-model` for every run, so
the grading is the same and the comparison is fair. Set it explicitly when you compare
providers: the default grading model follows the agent's provider. A model run at
different efforts shows as separate models, such as `claude-haiku-5-5 · high`.

## A result

![A result page: the scores, the accuracy and provenance checks, the SQL calls and the trace](/assets/review-result.webp)

A result page shows why an eval passed or failed in a run: what the agent answered, how
that answer was graded, which tables it read, and the steps it took to get there.

- **The cards:** accuracy and provenance against their thresholds, what the eval cost
  with its tokens under it (the agent and the grading together), and how many steps it
  took out of the limit.
- **Accuracy:** what was expected and what the agent answered, formatted the way the agent
  wrote it in markdown: tables, lists, bold and code. For `extract_match`, the
  value the grader pulled out and the difference, against the tolerance; for
  `llm_judge`, the judge's score (under the answer) and its reason. A
  [decision model](/docs/writing-evals/#using-a-decision-model-as-the-judge) judge gives no
  score or reason: the card gives the chance it put on the answer being correct, for example
  "85% chance it's correct", and the min score that chance has to reach. "Show the agent's full
  reply" shows the whole answer.
- **Provenance:** each expected source, with the database, schema and table the agent
  read, or "not read".
- **SQL calls:** every query the agent sent, in order, and whether it ran or failed.
  Open one to read it: a long query sent on one line is laid out over several lines, with
  its keywords coloured; one the agent already wrote over several lines keeps its own. Only
  the spacing changes, never the words or their case. The copy button copies the query exactly as
  the agent sent it, to run it again. The Trace shows queries the same way.
- **Trace:** the agent's steps, from the prompt to the final answer. Across from the
  prompt: how many steps it took, its tokens, what they cost and how long it took, and for
  an OpenRouter model the host that served it ("on DeepInfra", or "on 2 hosts"). "Show the raw text" under the final answer shows it exactly as the
  agent sent it, which is what the grading model read. Expand a step to see the tool call, what it returned, its tokens,
  cost and time, and on OpenRouter its host ("served by DeepInfra").
- **Grading:** what the grading model did, for `extract_match` and `llm_judge`. "› Reply"
  opens its full reply, as it came back, and how many tokens it spent thinking. Across from
  the grading method: its tokens, what they cost and how long it took, and on OpenRouter
  its host ("on PrimeIntellect"). A reply cut off at
  its token limit shows "Not graded" and why. `contains` calls no model, so the card says so.
  When the grading model is an alias such as `jev-latest` and the reply names the version
  that answered, the chip shows both: `jev-latest → jev-1.14.0`.

For the raw records of every call, use
[`honest-agent logs`](/docs/running-evals/#find-out-why-an-eval-failed).

:::tip[Idea: investigate with a coding agent]
To find out why an eval failed, open a coding agent, like Claude Code, in your agent's
repository and give it the eval's log:

```bash
uv run honest-agent logs --eval-id revenue_q4 > revenue_q4.log
```

With the log and your agent's code side by side (its instructions, tool descriptions
and data models), the coding agent can trace where the answer went wrong and suggest a
fix. The log includes what your tools returned, so only share it with a coding agent
you'd trust with that data.
:::

:::caution[The report shows what the agent saw]
Result pages include what the agent's tools returned: query results, table listings,
error messages. Treat the report folder like the data your agent can query, and keep it
out of git. Host it only behind a sign-in.
:::
