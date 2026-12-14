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

## Multiple tests

The default screen is the original single-test editor. Click **+ Add test** to
duplicate the current last test into a new independent editor, then change its
models, load, prompt mix, streaming, timeout or seed. Remove any extra test
before starting. The Run button shows the number of tests and the local runner
executes them in order, never concurrently with another test. Every test is
validated before the first request is sent. Seed is under Advanced.

The Tests tab summarizes each run. After a suite finishes, the Requests,
By model and By level tabs can show all tests or one selected test; request
numbers are shown as test.request (for example 2.5). The original live charts
and KPI cards still refer to the current or last test. JSON and CSV always
export the entire suite regardless of the selected results filter, including
test index/name, plan hashes and request IDs. Saved old text-suite settings
are migrated into visual test editors when possible.

The local API still accepts a tests array at /api/start for scripted runs.

## Reasoning benchmarks

Select **Reasoning effort** for each test in **Load**. A single test keeps the
same level for every request. To compare High and Low reproducibly, duplicate
the test, keep the same model, seed, prompts, token cap and load, then change
only the effort in the copy. Scripted suites accept `reasoning_effort` for each
test. Local workers use on/off, not effort levels.

The Requests tab and JSON/CSV separate what ProxyBench requested, what the
proxy reported sending, and provider-reported reasoning tokens (when offered).
A different reported effort may be an intentional group override. A missing
header or token count means **not reported**, not proof of acceptance or zero
reasoning. SimpleAI's optional response diagnostics also give a request ID
you can match in its Logs. Other gateways need not support these diagnostics.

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
Set streaming, seed and timeout per visual test. Start with a small smoke run before heavier workloads.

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

Compute error headers are recorded as error_code for immediate HTTP failures; X-Request-ID links client records to the proxy inference audit. SSE errors retain their structured code.
