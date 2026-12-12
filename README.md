# ProxyBench

A little local dashboard for load-testing an OpenAI-compatible AI proxy. It fires
N chat completions across a pool of workers, mixes six prompt-complexity levels
(including programming / background work), and shows live queue depth, latency
percentiles, time to first token and per-model / per-level breakdowns.

Everything runs on your machine: the browser talks to a local Python process on
`127.0.0.1:8787`, and that process talks to the proxy.

## Start

```bash
python3 ~/apps/proxybench/proxybench.py
```

A browser opens at <http://127.0.0.1:8787>. Or use **ProxyBench** from the app
launcher.

Paste your key in the app, or keep it out of the page entirely:

```bash
PROXY_API_KEY=sk-... python3 ~/apps/proxybench/proxybench.py
```

Defaults are `https://aiproxy.cekluka.com/v1` and the five `local/*` models.

## Dispatch modes

Pick one of the three buttons under **Load**:

- **Burst (default)** - all N requests are fired at the same moment. This is the
  rawest queue test: every request arrives before the proxy can answer any.
- **Paced** - at most *concurrency* requests are in flight; the rest wait in the
  client-side queue. Good for saturation and steady-state tests.
- **Realistic** - N requests arrive at random times over a *duration*, with
  quiet stretches and traffic spikes. Choose a **Traffic shape**:
  - `calm` - mostly a gentle background rate with a small surge or two.
  - `mixed` - a few surges separated by clear lulls.
  - `spiky` - frequent, dense bursts with long gaps between them.

  Requests are not throttled by a worker pool in this mode: arrivals alone drive
  the load, so a spike can put many requests in flight at once. The **Waiting**
  KPI counts requests whose arrival time has not come yet, the requests table
  lists upcoming tasks as `scheduled`, and the small ticks along the bottom of
  the **In flight** chart show the planned arrivals.

The default **Prompt mix** is `realistic`, which weights short interactive chat
most heavily and adds a steady share of coding / background work. `balanced`
uses the classic 40/30/20/10 weights, and `equal` gives every selected level the
same chance.

## Test suites

The **Test suite** box takes one test per line, so several runs can be queued
without touching the controls between them. Each line is a dispatch mode plus
optional `key=value` overrides; anything you leave out comes from the current
form. Blank lines and lines starting with `#` are ignored.

```text
# warm up, then saturate, then try a spike
burst total=20 name=warmup
paced total=60 concurrency=4 name=saturation
realistic total=80 duration=45 shape=spiky name=spike
```

Supported keys (aliases in parentheses):

| Key | Meaning |
| --- | --- |
| `name` (`test`, `label`) | Label shown in the Tests tab and exports |
| `mode` | `burst`, `paced` or `realistic` (can also be the first word) |
| `total` (`requests`, `n`) | Number of requests, 1-500 |
| `concurrency` (`conc`) | Paced in-flight limit; ignored by burst/realistic |
| `duration` (`seconds`) | Realistic run window in seconds |
| `shape` (`traffic`) | `calm`, `mixed` or `spiky` |
| `levels` (`level`) | Comma/space list, e.g. `trivial,short,coding` |
| `models` (`model`) | Comma list of names, substrings or 1-based indexes |
| `mix` | `realistic`, `balanced` or `equal` |
| `assignment` (`routing`) | `round-robin` or `random` |
| `stream` | `true`/`false` for streamed responses and TTFT |
| `max_tokens` | Per-test completion cap |
| `timeout` | Per-request timeout in seconds |

The same list can be supplied as JSON when the box starts with `[`, which is
convenient for scripts and agents:

```json
[
  {"name": "warmup", "mode": "burst", "total": 20},
  {"name": "saturation", "mode": "paced", "concurrency": 4, "total": 60},
  {"name": "spike", "mode": "realistic", "total": 80, "duration": 45, "shape": "spiky"}
]
```

All tests are validated before the first request is sent, so a typo on line 3
stops the whole suite with a message and starts nothing. Tests then run strictly
one after another: the next test does not begin until the previous run has fully
finished, and counters, in-flight requests, charts and results reset between
them. A suite can also be started through the local API by adding a `tests`
array to the `/api/start` body (the same fields as the form; `name` is optional).

While a suite runs, the **Tests** tab lists every test with its own requests,
OK/failed counts, p50/p95 and duration; the progress bar and note show the
overall position. **Cancel** stops the current test and marks the remaining ones
as skipped. A plain single run clears the old suite.

## Queue tests worth trying

- **Burst** - 50 requests all at once. Every request arrives before the proxy can
  answer any.
- **Paced saturation** - Paced with concurrency 2. Watch queued requests and p95
  climb.
- **Realistic spike** - Realistic, 60 requests over 45s, `spiky`. Compare p95
  during a spike with the quiet gaps around it; the arrival ticks make the shape
  obvious.
- **Calm vs spiky** - Run the same total/duration with `calm` and then `spiky`.
  Same average rate, very different queue behaviour.
- **Slow levels** - enable only *Medium* and *Long* to hold workers longer.
- **Coding load** - enable only *Coding* to simulate background programming
  work; these prompts ask for code and allow longer generations.
- **TTFT vs total** - tick **Stream (TTFT)**. Time to first token shows queueing
  delay; total latency adds generation time.
- **Model comparison** - select one model at a time and repeat the same run.

Each new run starts from zero; the last run is kept on the server so a page
refresh doesn't lose it. **JSON** / **CSV** export everything except the key,
including the dispatch mode, duration/shape and each request's planned
`arrival_at` offset. Suite exports also carry `test_index` / `test_name` on each
request and a per-test `suite.runs` summary.

## Reading the dashboard

| Metric | Meaning |
| --- | --- |
| Queued | Paced/burst: requests not yet sent (client-side worker queue) |
| Waiting | Realistic: requests whose scheduled arrival is still in the future |
| In flight | Requests waiting on the proxy right now |
| p50 / p95 | Median / tail latency over successful requests |
| Tok/s | Completion tokens per second of generation |
| TTFT | Time to first streamed token (streaming only) |

Per-model and per-level tables split the same numbers by routing target and
prompt complexity. In realistic mode, the requests table also shows the next
scheduled arrivals with a live countdown, and the In-flight chart uses that same
full time window so the quiet gaps and spikes line up with the load.

## Options

```
--port 8787          local port
--host 127.0.0.1     bind address
--base-url URL       default proxy base URL (still editable in the UI)
--no-open            don't open a browser
--insecure           skip TLS verification for outbound requests
```

Environment overrides: `PROXY_API_KEY`, `PROXY_BASE_URL`,
`PROXY_MODELS="model-a,model-b"`.

## Notes

- The key is held in memory for the run and is never written to disk by the
  server. "Remember key on this device" stores it in browser `localStorage`.
- Request payloads match the `curl` examples: `stream` toggle, `think: false`,
  `max_tokens` from the level preset (or your override).
- Realistic arrivals are generated once per run from a weighted intensity curve,
  so the schedule is fixed for that run (not resampled mid-run).
- The app refuses to start a second run while one is active; use **Cancel** to
  abort pending and in-flight requests. Cancel also wakes the realistic
  scheduler out of a quiet gap immediately.


## Reproducible benchmarks (v2)
Seed (default 42) fixes synthetic prompts, model assignments and planned arrivals
for identical workload settings. Exported prompt and plan SHA-256 hashes enable
comparison; actual dispatch timing and model generation remain nondeterministic.
The smoke, regression and stress presets set explicit streaming, seed and timeout
values. Use smoke before heavier workloads.

A successful streaming text request requires nonempty visible content and a
complete [DONE] event. Heartbeat comments do not count as TTFT. Explicit errors
or interrupted streams fail even with HTTP 200; partial output is retained.
No automatic POST retry occurs after transport failure. Fresh connections include
TCP/TLS overhead. Actual provider usage and backend counters are separate from
character-based estimates; backend generation rate requires matching timings.
Missing measurements stay null. The 600s socket idle timeout is not a total
request deadline. Existing saved settings may override it.

JSON and CSV export all suite runs through the local /api/export route, including
plan hashes, separate proxy and Cloudflare IDs, dispatch uncertainty and failure
categories. Export excludes credentials. CSV escapes spreadsheet formulas.
Run python -m unittest discover -s tests -v for regression tests.
