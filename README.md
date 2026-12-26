# Faultline

[SQL benchmark](https://adrianfuertes04.github.io/faultline/) · [Interactive dbt incident](https://adrianfuertes04.github.io/faultline/#checkout) · [Agent execution trace](https://adrianfuertes04.github.io/faultline/#runner) · [Test workflow](https://github.com/adrianfuertes04/faultline/actions/workflows/test.yml)

**Can a local coding model repair a metric that runs successfully but gives the wrong answer?**

I tested two repair strategies on 12 hand-written SQL bugs and 5,972,150 public New York taxi records. A small model solved seven cases on its first try. Feeding back failing test results alone recovered none. A second strategy that supplied a column catalog, a data profile and a fresh rewrite prompt recovered three more.

[Download the offline explorer](index.html?raw=1) or [inspect the distance interval fix](https://adrianfuertes04.github.io/faultline/#benchmark/boundary/profile/2). Select A or B to compare strategies. Press J and K to move between cases or / to search. Each attempt has a shareable URL. The explorer replays recorded runs. Python runs the model and the database.

![Faultline trace explorer showing a verified fix for a half-open interval](trace.png)

## Run locally

Use Python 3.12 and an activated virtual environment. From the repository root, run

```sh
python -m pip install -r requirements-api.txt
python server.py
```

Open [the local runner](http://127.0.0.1:8731/#runner). **Replay** uses the stored SQL proposals and runs dbt again in a temporary project. For **live inference**, install the [model dependencies](requirements-model.txt) and run `python fetch.py --model` before starting the server. No hosted model or API key is required.

The **Agent runs** tab shows the execution timeline. Select a step to inspect generated SQL, dbt checks or the patch. During a local run the viewer refreshes once per second. The [public sample](examples/live-trace.json) captures one complete 99.6-second local inference run on an RTX 4070 Laptop GPU. Timestamps are offsets from launch. Step duration includes setup such as loading weights, while decoding time measures generation only. GitHub Pages serves the recording and never contacts a local backend.

The API binds to loopback. Keep it local, with a single process per database. It accepts only the bundled checkout fixture and one job at a time. Restarting marks unfinished jobs as interrupted. The default history file is `runs/history.sqlite3`. To persist in PostgreSQL, set `FAULTLINE_DATABASE_URL` to a SQLAlchemy `postgresql+psycopg` URL for a dedicated database before startup. The server creates the `faultline_runs` table.

- `POST /api/runs` starts a run with JSON `{"mode":"replay"}` or `{"mode":"live"}` and the header `X-Faultline: local`.
- `GET /api/runs` returns the last 50 runs and local capabilities.
- `GET /api/runs/{id}` returns the execution events and final report.
- `GET /api/runs/{id}/patch` serves only a verified review patch.

Run `python check_api.py` for the SQLite integration tests. CI also runs them on an ephemeral PostgreSQL database.

## Try a dbt incident locally

The [checkout warehouse](warehouse/) is a separate, synthetic example. Split payments inflate bookings by 40% while paid totals remain correct. [Faultline](incident.py) reads dbt test results and model dependencies, tries a repair in a temporary project and produces a Git patch for review only after two sets of checks.

Run these commands from the repository root with a Python 3.12 virtual environment activated.

```sh
python -m pip install -r requirements-dbt.txt
python incident.py
git apply --check runs/checkout.patch
```

Default mode replays [saved local model proposals](examples/checkout.json) and executes real dbt builds. For fresh inference, install the model dependencies and fetch the weights below, then run `python incident.py --live`. Each run replaces the previous checkout outputs in `runs/`. The original SQL stays unchanged.

The first proposal groups by order as well as channel. dbt rejects it. A checkout-specific rule checks for inflated bookings, repeated payments and a passing payments reconciliation. It asks Qwen to aggregate the payments side before the join. The SQL parser limits the query to the fixture and restores dbt references. A second dataset includes a channel without any payments. A passing patch still needs human review.

This is a guided repair for one known failure pattern. The retry strategy was refined during development, and the two recorded generations were collected separately. This fixture is excluded from the 12-case benchmark.

### How the agent decides

The LangGraph workflow uses the same verification steps for recorded and live proposals. A healthy model exits before loading the LLM. A SQL validation error, exhausted retry budget or failed holdout stops the run without writing a patch. Successful runs record the executed nodes in `runs/checkout.json`.

```mermaid
flowchart LR
    D[Run dbt] -->|healthy| N[No change]
    D -->|failed checks| P[Propose SQL]
    P --> V[Validate SQL]
    V --> T[Rebuild and test]
    T -->|fanout evidence · once| R[Retry payments only]
    R --> V
    T -->|pass| H[Test unseen inputs]
    H -->|pass| A[Patch for review]
```

## A silent bug you can reproduce

Case 07 asks for trips in the interval [5, 10) miles. A SQL BETWEEN includes both endpoints. For vendor 1 in January this produces 56,439 trips instead of 55,543. The first proposed fix switches the upper bound to 9, losing valid fractional distances. The second strategy sees that miles is a DOUBLE and produces the correct open upper bound. The proposal matches every vendor in both months.

## Results

| Method | Verified on January and February | Recovered after first attempt |
| --- | ---: | ---: |
| Single generation | 7 / 12 | — |
| [Test feedback, up to three tries](reports/retry.json) | 7 / 12 | 0 |
| [Profile and rewrite, up to three tries](reports/profile.json) | 10 / 12 | 3 |

The same first SQL was generated in both runs for all 12 cases. The failures that remained were total charges and refunds. The model double-counted components already present in the total and tried to compare a numeric payment code with a text label. Inspect cases 01 and 06 to see the rejected proposals.

**Interpretation.** These are exploratory observations on a small development set. The second strategy was designed after looking at failures. It changes the prompt and context together. February is hidden from the model during generation, but the tasks are the same. Matching two snapshots cannot prove semantic equivalence. There are no production incidents or claimed business savings in this benchmark.

## What runs

1. [Fetch](fetch.py) downloads the January and February 2024 Yellow Taxi files from [NYC TLC](https://www.nyc.gov/site/tlc/about/tlc-trip-record-data.page). The local DuckDB tables contain 2,964,624 and 3,007,526 rows. These are source file counts, with no date filtering. No employer data is used.
2. [Cases](cases.py) describe a metric contract, a deliberately wrong query and a reference implementation. The model is shown the contract and broken SQL. Reference SQL is available to the evaluator only.
3. [Repair](run.py) uses [Qwen2.5-Coder-1.5B-Instruct](https://huggingface.co/Qwen/Qwen2.5-Coder-1.5B-Instruct) with greedy decoding and at most 128 new tokens per attempt. On a failure, one strategy appends test feedback. The other starts a new conversation with the failed proposal, feedback, data dictionary and January column statistics. Both stop at the first January pass or after three proposals.
4. [Grading](grader.py) parses a limited single-table SELECT dialect with SQLGlot and runs it against an in-memory DuckDB with external access disabled. Group keys must match exactly. Values use absolute and relative tolerances of 1e-7. The loop sees at most two example mismatches. February is evaluated after generation ends. A repair counts only if it passes both months.
5. [Tests](test_lab.py) verify the retry budget, early stopping, first attempt parity, query scope and recorded results. The [viewer](viewer.html) renders the actual model output and per-attempt generation time. Timing excludes model loading and grading.

This local harness is for the included tasks and trusted model files. It has no production credentials, arbitrary database connection or automatic deployment.

## Reproduce

Use Python 3.12 in a virtual environment. For a lightweight replay, download about 100 MB of public data. No GPU or model is required to verify saved SQL.

```sh
python -m pip install -r requirements.txt
python fetch.py
python -m unittest -v
python render.py
```

For fresh inference install [PyTorch](https://pytorch.org/get-started/locally/) for your hardware and the model dependencies. The pinned model adds about 3.1 GB. Recorded runs used PyTorch 2.5.1 with CUDA 12.1 and an RTX 4070 Laptop GPU. CPU fallback uses float32 and may produce different results.

```sh
python -m pip install -r requirements-model.txt
python fetch.py --model
python run.py
python run.py --profile
```

Each command writes the latest experiment to `runs/latest.json`. Save a copy before running the next experiment to keep both. Committed reports stay unchanged. Local caches, virtual environments and new runs are ignored by Git.

## Inspect the evidence over MCP

The optional [review server](review_server.py) exposes four read-only tools over standard input and output. It reads the bundled reports and synthetic CSVs. It does not execute user SQL, call a model or change files.

```sh
python -m pip install -r requirements-mcp.txt
python check_mcp.py
```

The integration test starts a temporary server, calls every tool through an MCP client and closes the session. To use it with a local client, set the command to the virtual environment's Python executable and pass the absolute path of `review_server.py` as its sole argument.

| Tool | Purpose |
| --- | --- |
| `compare_strategies` | Compare outcomes, attempt counts and output tokens for the 12 cases. |
| `inspect_case` | Retrieve the SQL and month-by-month test feedback for one case and strategy. |
| `trace_duplicate_bookings` | Recompute the overstatement by order from the original seed files. |
| `inspect_checkout` | Inspect an incident stage and retrieve the review patch at the holdout stage. |

## Viewer development

Edit `viewer.html` and the files in `ui/`, then run `python render.py`. The output is a single offline file with both recorded runs, the checkout example and the [Geist fonts](https://github.com/vercel/geist-font) with their licenses. Run `python -m pip install playwright`, `python -m playwright install chromium` and `python check_viewer.py` to test keyboard navigation, deep links, comparison views and screen widths from 320 to 1366 pixels.

## Next milestone

Freeze the prompts and evaluate on unseen dbt changes with late arrivals, incremental backfills and healthy changes that should be left untouched. Track false edits alongside verified repairs, token use and latency.
