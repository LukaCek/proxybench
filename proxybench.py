#!/usr/bin/env python3
"""ProxyBench - a local dashboard for load-testing an OpenAI-compatible proxy.

Run:
    python3 proxybench.py
    PROXY_API_KEY=... python3 proxybench.py --no-open

The browser only talks to this process on 127.0.0.1; this process talks to the
proxy. The API key is kept in memory for the duration of a run and is never
written to disk by the server (the page can optionally remember it locally).
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import queue
import random
import re
import socket
import ssl
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse
from proxybench_reliability import (parse_seed, prompt_hash, public_config, plan_hash,
    read_sse, read_json_completion, classify_http, send_once, summarize, ResponseFailure)

REASONING_EFFORTS = frozenset(("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"))


def reasoning_config(value, models):
    if value is None or value == "":
        return None
    if not isinstance(value, str) or value not in REASONING_EFFORTS | {"on"}:
        raise ConfigError("Invalid reasoning effort.")
    local = [m.startswith("local/") for m in models]
    if value == "on" and not all(local):
        raise ConfigError("Thinking on is for local workers. Select an effort for cloud models.")
    if value not in {"on", "none"} and any(local):
        raise ConfigError("Local workers support thinking on/off, not effort levels. Run cloud and local models separately.")
    return value


APP_DIR = os.path.dirname(os.path.abspath(__file__))
UI_FILE = os.path.join(APP_DIR, "ui.html")

DEFAULT_BASE_URL = os.environ.get("PROXY_BASE_URL", "https://aiproxy.cekluka.com/v1")
DEFAULT_MODELS = [
    "local/qwen35-0.8b-q4",
    "local/qwen35-2b-q4",
    "local/qwen35-4b-q4",
    "local/qwen35-9b-q4",
    "local/custom-215e68bf64f8ef8f",
]
_env_models = os.environ.get("PROXY_MODELS", "").strip()
if _env_models:
    DEFAULT_MODELS = [m.strip() for m in _env_models.split(",") if m.strip()]

MAX_REQUESTS = 500
MAX_SUITE_TESTS = 60

CONTEXT_PARAGRAPH = (
    "A work queue decouples the arrival of jobs from the workers that execute them. "
    "Each job waits in the queue until a worker becomes free, so wait time grows as "
    "the arrival rate approaches total service capacity. When arrivals exceed capacity "
    "for long enough the queue grows without bound and latency becomes unpredictable. "
    "Operators watch queue depth, service time and utilization together, because any "
    "one of them alone can hide an overloaded system. Backpressure, admission control "
    "and fair scheduling keep the system responsive, while retries must be bounded to "
    "avoid amplifying load during an incident. "
)

LEVELS = {
    "trivial": {
        "label": "Trivial",
        "weight": 40,
        "realistic_weight": 44,
        "max_tokens": 24,
        "desc": "One-word answers, minimal generation",
        "prompts": [
            "Reply with only the number: 17 + 25 =",
            "Reply with only the number: 9 x 7 =",
            "Reply with only the next number: 2, 4, 8, 16,",
            "Reply with only the capital city of Japan.",
            "Reply with only the word: ping",
        ],
    },
    "short": {
        "label": "Short",
        "weight": 30,
        "realistic_weight": 24,
        "max_tokens": 80,
        "desc": "One sentence or a short list",
        "prompts": [
            "In one sentence, name three prime numbers greater than 50.",
            "In one sentence, explain what a hash table is.",
            "List three differences between TCP and UDP. Keep it under 40 words.",
            "In one short sentence, what does HTTP status 429 mean?",
        ],
    },
    "medium": {
        "label": "Medium",
        "weight": 20,
        "realistic_weight": 10,
        "max_tokens": 200,
        "desc": "A few sentences of reasoning",
        "prompts": [
            "Explain in exactly three sentences why the sky appears blue during the day.",
            "Write a short paragraph (60-80 words) explaining the difference between latency and throughput.",
            "Give a numbered list of four practical tips for speeding up a slow PostgreSQL query. Keep each tip to one sentence.",
            "A web server handles 20 requests per second and each takes 2 seconds. Explain in 3-4 sentences why the queue grows, and give one way to fix it.",
        ],
    },
    "long": {
        "label": "Long",
        "weight": 10,
        "realistic_weight": 4,
        "max_tokens": 400,
        "desc": "Longer generation, highest token cost",
        "prompts": [
            "Write a clear paragraph of about 120 words explaining how a worker pool with a bounded queue behaves when arrival rate briefly exceeds service capacity. Mention queue depth, wait time and backpressure.",
            "Write a 150-word technical note on the difference between concurrency and parallelism, with one example of each. Use plain language.",
            "Explain, in about 120 words, how to interpret p50, p95 and p99 latency when load testing an API. Include why averages can mislead.",
            "Draft a concise incident update (100-140 words) for an AI inference service that is queueing requests during a traffic spike. Mention impact, current mitigation and next update time.",
        ],
    },
    "code": {
        "label": "Coding",
        "weight": 15,
        "realistic_weight": 15,
        "max_tokens": 320,
        "desc": "Background / programming task with longer output",
        "prompts": [
            "Write a Python function `merge_intervals(intervals)` that merges overlapping intervals. Include a short docstring and three test cases.",
            "Write a SQL query that returns the top 5 customers by total order value in the last 30 days. Assume tables customers(id, name) and orders(customer_id, total, created_at).",
            "Rewrite this loop as a list comprehension and explain the change in two sentences: `out = []` then `for x in xs: if x > 0: out.append(x * 2)`.",
            "Write a bash one-liner that finds the 10 largest files under the current directory and prints them with human-readable sizes.",
            "Implement a small LRU cache class in Python with get and put methods. Keep it under 40 lines and include one usage example.",
            "Write a JavaScript function that debounces another function by a given delay. Explain how the timer and arguments are handled.",
            "Given a table events(user_id, event_name, created_at), write a query that counts daily active users for the last 14 days.",
            "Write a Python script that reads a CSV of users, removes duplicate email addresses, and writes the cleaned rows to a new file. Handle missing values.",
        ],
    },
    "context": {
        "label": "Long input",
        "weight": 5,
        "realistic_weight": 3,
        "max_tokens": 120,
        "desc": "Large prompt, tests prefill and context handling",
        "prompts": [],
    },
}

class ConfigError(ValueError):
    pass


class BusyError(RuntimeError):
    pass


class CancelledError(RuntimeError):
    pass


def clamp_int(value, lo, hi, default):
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, number))


def clamp_float(value, lo, hi, default):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, number))


def make_prompt(level, rng):
    if level == "context":
        reps = rng.choice([8, 10, 12])
        passage = "\n\n".join(f"{i + 1}. {CONTEXT_PARAGRAPH}" for i in range(reps))
        question = rng.choice(
            [
                "In two sentences, summarize what the passage says about queue depth and latency.",
                "In one sentence, what happens when the arrival rate exceeds service capacity?",
                "List two mechanisms the passage mentions that keep an overloaded system responsive.",
            ]
        )
        return f"{passage}\n\nQuestion: {question}"
    return rng.choice(LEVELS[level]["prompts"])


def level_weight(level, mix):
    if mix == "equal":
        return 1
    if mix == "realistic":
        return LEVELS[level].get("realistic_weight", LEVELS[level]["weight"])
    return LEVELS[level]["weight"]


def make_schedule(total, duration, shape, rng):
    """Return `total` arrival offsets (seconds) inside the run window.

    The timeline is sampled from a weighted intensity curve: a slowly drifting
    base rate, a few dense spikes, and quiet gaps. Sampling the cumulative
    weights gives exactly `total` arrivals while still producing calm stretches.
    """
    duration = max(3.0, float(duration))
    total = max(0, int(total))
    if total == 0:
        return []
    if total == 1:
        return [duration * 0.15]

    shapes = {
        "calm": {
            "spikes": (1, 2),
            "amp": (3.0, 5.5),
            "width": (0.010, 0.022),
            "quiet": 0.22,
            "quiet_gaps": (1, 2),
        },
        "mixed": {
            "spikes": (2, 4),
            "amp": (4.5, 8.0),
            "width": (0.008, 0.016),
            "quiet": 0.32,
            "quiet_gaps": (2, 3),
        },
        "spiky": {
            "spikes": (3, 6),
            "amp": (6.0, 12.0),
            "width": (0.005, 0.012),
            "quiet": 0.42,
            "quiet_gaps": (2, 4),
        },
    }
    profile = shapes.get(shape, shapes["mixed"])
    slots = max(80, min(4800, int(duration * 12)))
    intensity = [1.0] * slots

    # Slow drift so even the background rate breathes a little.
    phase = rng.uniform(0, math.tau)
    cycles = rng.uniform(0.7, 1.8)
    for index in range(slots):
        drift = 0.72 + 0.38 * math.sin(phase + cycles * math.tau * index / slots)
        intensity[index] *= max(0.25, drift) * rng.uniform(0.9, 1.1)

    # Quiet stretches: flatten a few gaps, away from the very edges.
    quiet_budget = int(slots * profile["quiet"])
    for _ in range(rng.randint(*profile["quiet_gaps"])):
        if quiet_budget <= 0:
            break
        width = max(2, min(quiet_budget, int(slots * rng.uniform(0.05, 0.13))))
        start = rng.randint(int(slots * 0.06), max(int(slots * 0.06), slots - width - 1))
        for index in range(start, min(slots, start + width)):
            intensity[index] = 0.04
        quiet_budget -= width

    # Spikes: dense clusters of arrivals spread across the window.
    spike_count = rng.randint(*profile["spikes"])
    spike_count = max(1, min(spike_count, max(1, total // 3)))
    for spike in range(spike_count):
        center = slots * (spike + 0.5) / spike_count + rng.uniform(-0.08, 0.08) * slots
        width = max(0.7, slots * rng.uniform(*profile["width"]))
        amp = rng.uniform(*profile["amp"])
        reach = width * 3.2
        low = max(0, int(center - reach))
        high = min(slots, int(center + reach) + 1)
        for index in range(low, high):
            distance = (index - center) / width
            intensity[index] += amp * math.exp(-0.5 * distance * distance)

    cumulative = []
    running = 0.0
    for value in intensity:
        running += value
        cumulative.append(running)
    if running <= 0:
        cumulative = [float(index + 1) for index in range(slots)]
        running = float(slots)

    draws = sorted(rng.random() * running for _ in range(total))
    offsets = []
    cursor = 0
    slot_width = duration / slots
    for draw in draws:
        while cursor < slots - 1 and cumulative[cursor] < draw:
            cursor += 1
        previous = cumulative[cursor - 1] if cursor else 0.0
        span = max(1e-9, cumulative[cursor] - previous)
        inside = min(1.0, max(0.0, (draw - previous) / span))
        offsets.append((cursor + inside) * slot_width)
    return offsets


def make_tasks(cfg):
    rng = random.Random(cfg["seed"])
    weights = [level_weight(level, cfg["mix"]) for level in cfg["levels"]]
    tasks = []
    for index in range(cfg["total"]):
        level = rng.choices(cfg["levels"], weights=weights, k=1)[0]
        if cfg["assignment"] == "round-robin":
            model = cfg["models"][index % len(cfg["models"])]
        else:
            model = rng.choice(cfg["models"])
        tasks.append(
            {
                "seq": index + 1,
                "level": level,
                "model": model,
                "prompt": make_prompt(level, rng),
                "max_tokens": cfg["max_tokens"] or LEVELS[level]["max_tokens"],
            }
        )
    if cfg.get("mode") == "realistic":
        offsets = make_schedule(len(tasks), cfg["duration"], cfg["shape"], random.Random(cfg["seed"] ^ 0x9E3779B9))
        for task, offset in zip(tasks, offsets):
            task["at"] = round(offset, 3)
    return tasks


def build_config(raw, insecure=False):
    if not isinstance(raw, dict):
        raise ConfigError("Invalid configuration.")

    base_url = str(raw.get("base_url") or DEFAULT_BASE_URL).strip()
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ConfigError("Base URL must look like https://host/v1")

    path = parsed.path.rstrip("/")
    if not path.endswith("/chat/completions"):
        path += "/chat/completions"

    models = raw.get("models")
    if not isinstance(models, list) or not models:
        raise ConfigError("Select at least one model.")
    models = [str(m).strip() for m in models if str(m).strip()][:25]
    if not models:
        raise ConfigError("Select at least one model.")

    levels = raw.get("levels")
    if not isinstance(levels, list) or not levels:
        raise ConfigError("Select at least one prompt level.")
    levels = [str(level) for level in levels if str(level) in LEVELS]
    if not levels:
        raise ConfigError("Select at least one prompt level.")

    api_key = str(raw.get("api_key") or "").strip()
    if not api_key:
        api_key = os.environ.get("PROXY_API_KEY", "").strip()
    if not api_key:
        raise ConfigError(
            "No API key. Enter one in the app, or set PROXY_API_KEY before starting the server."
        )

    total = clamp_int(raw.get("total"), 1, MAX_REQUESTS, 50)
    raw_concurrency = clamp_int(raw.get("concurrency"), 0, total, 5)
    mode = str(raw.get("mode") or "").strip().lower()
    if mode not in ("burst", "paced", "realistic"):
        # Older clients only send concurrency; 0 meant "all at once".
        mode = "burst" if raw_concurrency == 0 else "paced"
    if mode == "burst":
        concurrency = 0
        workers = total
    elif mode == "paced":
        concurrency = max(1, raw_concurrency)
        workers = min(concurrency, total)
    else:
        concurrency = 0
        workers = 0  # arrival timing drives the load, not a worker pool
    duration = (
        clamp_float(raw.get("duration"), 5, 600, 60) if mode == "realistic" else 0.0
    )
    shape = str(raw.get("shape") or "mixed").strip().lower()
    if shape not in ("calm", "mixed", "spiky"):
        shape = "mixed"

    mix = str(raw.get("mix") or "").strip().lower()
    if mix not in ("balanced", "equal", "realistic"):
        mix = "balanced"

    max_tokens_raw = raw.get("max_tokens")
    max_tokens = (
        clamp_int(max_tokens_raw, 8, 8192, 128)
        if max_tokens_raw not in (None, "", 0)
        else None
    )

    try:
        seed = parse_seed(raw.get("seed"))
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    if insecure:
        ssl_context = ssl._create_unverified_context()
    else:
        ssl_context = ssl.create_default_context()

    return {
        "base_url": base_url,
        "scheme": parsed.scheme,
        "host": parsed.hostname,
        "port": parsed.port or (443 if parsed.scheme == "https" else 80),
        "path": path,
        "api_key": api_key,
        "models": models,
        "levels": levels,
        "mix": mix,
        "assignment": "random" if raw.get("assignment") == "random" else "round-robin",
        "mode": mode,
        "duration": duration,
        "shape": shape,
        "total": total,
        "concurrency": concurrency,
        "workers": workers,
        "max_tokens": max_tokens,
        "timeout": clamp_float(raw.get("timeout"), 5, 600, 600),
        "seed": seed,
        "stream": bool(raw.get("stream")),
        "reasoning_effort": reasoning_config(raw.get("reasoning_effort"), models),
        "ssl_context": ssl_context,
    }


def default_test_name(cfg):
    if cfg["mode"] == "realistic":
        return f"realistic {cfg['total']} / {cfg['duration']:g}s {cfg['shape']}"
    if cfg["mode"] == "paced":
        return f"paced {cfg['total']} c{cfg['concurrency']}"
    return f"burst {cfg['total']}"


def parse_completion(obj):
    content = ""
    served = obj.get("model")
    choices = obj.get("choices") or []
    if choices:
        message = choices[0].get("message") or {}
        content = message.get("content") or ""
        if isinstance(content, list):
            content = "".join(
                part.get("text", "") for part in content if isinstance(part, dict)
            )
        if not isinstance(content, str):
            content = str(content)
    return content, (obj.get("usage") or {}), served


def preview_text(text, limit=400):
    cleaned = re.sub(r"\s+", " ", text or "").strip()
    if not cleaned:
        return "(empty response)"
    return cleaned[:limit]


def error_message(raw, status):
    text = raw.decode("utf-8", "replace").strip()
    try:
        obj = json.loads(text)
        if not isinstance(obj, dict):
            return f"HTTP {status}"
        error = obj.get("error")
        if isinstance(error, dict):
            message = error.get("message") or error.get("code")
            if message:
                return f"HTTP {status}: {message}"[:400]
        if isinstance(error, str):
            return f"HTTP {status}: {error}"[:400]
        if isinstance(obj.get("message"), str):
            return f"HTTP {status}: {obj['message']}"[:400]
    except (ValueError, TypeError):
        pass
    return (f"HTTP {status}: {text}" if text else f"HTTP {status}")[:400]


def apply_usage(result, usage, content):
    if usage:
        result["prompt_tokens"] = usage.get("prompt_tokens")
        result["completion_tokens"] = usage.get("completion_tokens")
        result["total_tokens"] = usage.get("total_tokens")
    if result.get("completion_tokens") is None:
        estimate = round(len(content) / 4) if content else 0
        result["completion_tokens"] = estimate
        result["tokens_estimated"] = True


def make_plan(tasks):
    return [
        {
            "seq": task["seq"],
            "model": task["model"],
            "level": task["level"],
            "at": task.get("at", 0.0),
            "prompt_sha256": prompt_hash(task["prompt"]),
            "max_tokens": task["max_tokens"],
        }
        for task in tasks
    ]


def percentile(sorted_values, fraction):
    if not sorted_values:
        return None
    index = max(
        0, min(len(sorted_values) - 1, math.ceil(fraction * len(sorted_values)) - 1)
    )
    return round(sorted_values[index], 1)


def test_meta(cfg, name, index, total):
    return {
        "suite_id": None,
        "index": index,
        "total": total,
        "name": name,
        "mode": cfg["mode"],
        "requests": cfg["total"],
        "concurrency": cfg["concurrency"],
        "duration": cfg["duration"],
        "shape": cfg["shape"],
        "levels": list(cfg["levels"]),
        "stream": cfg["stream"],
        "config": public_config(cfg),
    }


def skipped_summary(meta, error=None):
    return {
        "type": "suite_test_finished",
        "suite_id": meta.get("suite_id"),
        "index": meta["index"],
        "name": meta["name"],
        "status": "skipped",
        "error": error,
        "mode": meta["mode"],
        "total": meta["requests"],
        "done": 0,
        "ok": 0,
        "failed": 0,
        "cancelled": False,
        "started_at": None,
        "finished_at": None,
        "duration_ms": None,
        "avg_ms": None,
        "p50_ms": None,
        "p95_ms": None,
        "max_ms": None,
        "rps": None,
        "completion_tokens": 0,
        "tokens_per_s": None,
    }


class Runner:
    def __init__(self):
        self.lock = threading.RLock()
        self.subscribers = set()
        self.running = False
        self.cancelled = False
        self.run_id = None
        self.cfg = None
        self.started_at = 0.0
        self.finished_at = 0.0
        self.total = 0
        self.done = 0
        self.ok = 0
        self.failed = 0
        self.results = []
        self.inflight = {}
        self.conns = {}
        self.workers_left = 0
        self.q = None
        self.mode = "burst"
        self.duration = 0.0
        self.shape = "mixed"
        self.plan = []
        self.arrivals = []
        self.dispatched = 0
        self.active = 0
        self.scheduler_done = False
        self.stop_event = threading.Event()
        self.run_done = threading.Event()
        self.active_test = None
        self.suite_id = None
        self.suite_active = False
        self.suite_cancelled = False
        self.suite_index = -1
        self.suite_total = 0
        self.suite_tests = []
        self.suite_runs = []
        self.suite_archive = []
        self.suite_started_at = 0.0
        self.suite_finished_at = 0.0

    # -- events -----------------------------------------------------------
    def subscribe(self):
        channel = queue.Queue(maxsize=20000)
        with self.lock:
            self.subscribers.add(channel)
        return channel

    def unsubscribe(self, channel):
        with self.lock:
            self.subscribers.discard(channel)

    def emit(self, event):
        payload = json.dumps(event, separators=(",", ":"), default=str)
        with self.lock:
            channels = list(self.subscribers)
        for channel in channels:
            try:
                channel.put_nowait(payload)
            except queue.Full:
                pass

    # -- lifecycle --------------------------------------------------------
    def start(self, cfg):
        tasks = make_tasks(cfg)
        return self._begin_run(cfg, tasks, meta=None, require_idle=True)

    def _begin_run(self, cfg, tasks, meta, require_idle=False):
        with self.lock:
            if require_idle and (self.running or self.suite_active):
                raise BusyError("A test is already running.")
            if self.suite_active and self.suite_cancelled:
                raise CancelledError("The test suite was cancelled.")
            if meta is None and not self.suite_active:
                # A standalone run clears the previous suite so state from an
                # older suite cannot leak into this run.
                self.suite_id = None
                self.suite_cancelled = False
                self.suite_index = -1
                self.suite_total = 0
                self.suite_tests = []
                self.suite_runs = []
                self.suite_archive = []
                self.suite_started_at = 0.0
                self.suite_finished_at = 0.0
            self.running = True
            self.cancelled = False
            self.cfg = cfg
            self.run_id = (
                f"run-{int(time.time() * 1000)}-{random.randrange(0x1000):03x}"
            )
            self.started_at = time.time()
            self.finished_at = 0.0
            self.total = len(tasks)
            self.done = self.ok = self.failed = 0
            self.results = []
            self.inflight = {}
            self.conns = {}
            self.workers_left = cfg["workers"]
            self.mode = cfg["mode"]
            self.duration = cfg["duration"]
            self.shape = cfg["shape"]
            self.plan = make_plan(tasks)
            self.plan_sha256 = plan_hash(cfg, self.plan)
            self.arrivals = (
                [task.get("at", 0.0) for task in tasks]
                if cfg["mode"] == "realistic"
                else []
            )
            self.dispatched = 0
            self.active = 0
            self.scheduler_done = False
            self.stop_event = threading.Event()
            self.run_done = threading.Event()
            self.active_test = meta
            self.q = queue.Queue() if cfg["mode"] != "realistic" else None
            if self.q is not None:
                for task in tasks:
                    self.q.put(task)
                for _ in range(cfg["workers"]):
                    self.q.put(None)
            run_id = self.run_id
            started_at = self.started_at
            workers = cfg["workers"]
            mode = cfg["mode"]
            duration = cfg["duration"]
            shape = cfg["shape"]
            plan = list(self.plan)
            arrivals = list(self.arrivals)

        self.emit(
            {
                "type": "run_started",
                "run_id": run_id,
                "total": len(tasks),
                "mode": mode,
                "duration": duration,
                "shape": shape,
                "concurrency": cfg["concurrency"],
                "workers": workers,
                "started_at": started_at,
                "models": cfg["models"],
                "levels": cfg["levels"],
                "mix": cfg["mix"],
                "stream": cfg["stream"],
                "plan": plan,
                "config": public_config(cfg),
                "plan_sha256": self.plan_sha256,
                "arrivals": arrivals,
                "test": meta,
            }
        )
        if mode == "realistic":
            threading.Thread(
                target=self._realistic_scheduler,
                args=(cfg, tasks),
                name="pb-scheduler",
                daemon=True,
            ).start()
        else:
            for index in range(workers):
                threading.Thread(
                    target=self._worker,
                    args=(cfg,),
                    name=f"pb-worker-{index + 1}",
                    daemon=True,
                ).start()
        if meta:
            print(
                f"[{self.suite_id}] test {meta['index'] + 1}/{meta['total']} "
                f"{meta['name']}: {mode} {len(tasks)}, run {run_id}",
                flush=True,
            )
        return run_id

    def start_suite(self, entries):
        """Run a list of already-validated {name, cfg, tasks} entries in order."""
        if not entries:
            raise ConfigError("A test suite needs at least one test.")
        with self.lock:
            if self.running or self.suite_active:
                raise BusyError("A test is already running.")
            self.running = True  # reserve the runner until the suite thread begins
            self.cancelled = False
            self.suite_id = (
                f"suite-{int(time.time() * 1000)}-{random.randrange(0x1000):03x}"
            )
            self.suite_active = True
            self.suite_cancelled = False
            self.suite_index = -1
            self.suite_total = len(entries)
            self.suite_tests = [
                {
                    **test_meta(entry["cfg"], entry["name"], index, len(entries)),
                    "suite_id": self.suite_id,
                }
                for index, entry in enumerate(entries)
            ]
            self.suite_runs = []
            self.suite_archive = []
            self.suite_started_at = time.time()
            self.suite_finished_at = 0.0
            suite_id = self.suite_id
            tests = list(self.suite_tests)
            started_at = self.suite_started_at

        self.emit(
            {
                "type": "suite_started",
                "suite_id": suite_id,
                "total": len(entries),
                "started_at": started_at,
                "tests": tests,
            }
        )
        threading.Thread(
            target=self._suite_runner,
            args=(entries, suite_id),
            name="pb-suite",
            daemon=True,
        ).start()
        return suite_id

    def _suite_runner(self, entries, suite_id):
        """Execute suite tests strictly one after another."""
        try:
            for index, entry in enumerate(entries):
                with self.lock:
                    if self.suite_cancelled or self.cancelled:
                        break
                    self.suite_index = index
                meta = self.suite_tests[index]
                try:
                    run_id = self._begin_run(
                        entry["cfg"], entry["tasks"], meta, require_idle=False
                    )
                except Exception as exc:  # noqa: BLE001 - record and keep the suite alive
                    summary = skipped_summary(meta, f"{exc.__class__.__name__}: {exc}")
                    with self.lock:
                        self.suite_runs.append(summary)
                    self.emit(dict(summary))
                    continue

                run_done = self.run_done
                while not run_done.wait(0.2):
                    if self.suite_cancelled:
                        self.cancel()
                with self.lock:
                    cancelled = self.cancelled
                summary = self._run_summary(meta, run_id, cancelled)
                with self.lock:
                    self.suite_runs.append(summary)
                    self.suite_archive.append(self._export_run())
                self.emit(dict(summary))
                if self.suite_cancelled:
                    break
        finally:
            self._finish_suite(suite_id)

    def _run_summary(self, meta, run_id, cancelled):
        with self.lock:
            started_at = self.started_at
            finished_at = self.finished_at or time.time()
            results = list(self.results)
            total = self.total
            done = self.done
            ok = self.ok
            failed = self.failed
        latencies = sorted(
            result["latency_ms"]
            for result in results
            if result.get("ok") and isinstance(result.get("latency_ms"), (int, float))
        )
        elapsed = max(0.0, finished_at - started_at)
        return {
            "type": "suite_test_finished",
            "suite_id": self.suite_id,
            "index": meta["index"],
            "name": meta["name"],
            "status": "cancelled" if cancelled else "done",
            "run_id": run_id,
            "mode": meta["mode"],
            "total": total,
            "done": done,
            "ok": ok,
            "failed": failed,
            "cancelled": bool(cancelled),
            "started_at": started_at,
            "finished_at": finished_at,
            "duration_ms": round(elapsed * 1000, 1),
            "avg_ms": round(sum(latencies) / len(latencies), 1) if latencies else None,
            "p50_ms": percentile(latencies, 0.5),
            "p95_ms": percentile(latencies, 0.95),
            "max_ms": latencies[-1] if latencies else None,
            "rps": round(done / elapsed, 2) if elapsed > 0 else None,
            **summarize(results, elapsed),
        }

    def _finish_suite(self, suite_id):
        with self.lock:
            if not self.suite_active:
                return
            self.suite_active = False
            self.running = False
            self.suite_finished_at = time.time()
            tests = list(self.suite_tests)
            runs = list(self.suite_runs)
            done_indexes = {run["index"] for run in runs}
            for index, meta in enumerate(tests):
                if index not in done_indexes:
                    runs.append(skipped_summary(meta))
            runs.sort(key=lambda run: run["index"])
            self.suite_runs = runs
            event = {
                "type": "suite_finished",
                "suite_id": suite_id,
                "cancelled": self.suite_cancelled,
                "started_at": self.suite_started_at,
                "finished_at": self.suite_finished_at,
                "duration_ms": round(
                    (self.suite_finished_at - self.suite_started_at) * 1000, 1
                ),
                "runs": [dict(run) for run in runs],
            }
        self.emit(event)

    def cancel(self):
        with self.lock:
            if not self.running and not self.suite_active:
                return False
            self.cancelled = True
            if self.suite_active:
                self.suite_cancelled = True
            self.stop_event.set()
            connections = list(self.conns.values())
        for connection in connections:
            sock = getattr(connection, "sock", None)
            try:
                if sock is not None:
                    sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                connection.close()
            except OSError:
                pass
        return True

    def _finish(self):
        with self.lock:
            if not self.running:
                return
            self.running = False
            self.finished_at = time.time()
            self.run_done.set()
            event = {
                "type": "run_finished",
                "run_id": self.run_id,
                "cancelled": self.cancelled,
                "total": self.total,
                "done": self.done,
                "ok": self.ok,
                "failed": self.failed,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "duration_ms": round(
                    (self.finished_at - self.started_at) * 1000, 1
                ),
                "test": self.active_test,
            }
        self.emit(event)

    # -- snapshot ---------------------------------------------------------
    def snapshot(self):
        with self.lock:
            cfg = self.cfg or {}
            return {
                "running": self.running,
                "run_id": self.run_id,
                "cancelled": self.cancelled,
                "total": self.total,
                "done": self.done,
                "ok": self.ok,
                "failed": self.failed,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "mode": self.mode,
                "duration": self.duration,
                "shape": self.shape,
                "concurrency": cfg.get("concurrency", 0),
                "workers": cfg.get("workers", 0),
                "stream": cfg.get("stream", False),
                "models": cfg.get("models", []),
                "levels": cfg.get("levels", []),
                "plan": list(self.plan),
                "config": public_config(cfg),
                "plan_sha256": getattr(self, "plan_sha256", None),
                "arrivals": list(self.arrivals),
                "dispatched": self.dispatched,
                "results": list(self.results),
                "inflight": list(self.inflight.values()),
                "test": dict(self.active_test) if self.active_test else None,
                "suite": {
                    "id": self.suite_id,
                    "running": self.suite_active,
                    "cancelled": self.suite_cancelled,
                    "index": self.suite_index,
                    "total": self.suite_total,
                    "started_at": self.suite_started_at,
                    "finished_at": self.suite_finished_at,
                    "tests": [dict(test) for test in self.suite_tests],
                    "runs": [dict(run) for run in self.suite_runs],
                }
                if self.suite_id
                else None,
            }

    def _export_run(self):
        # Caller holds the reentrant lock.
        return {"run_id": self.run_id, "test": self.active_test,
                "config": public_config(self.cfg or {}), "plan": list(self.plan),
                "plan_sha256": getattr(self, "plan_sha256", None),
                "results": list(self.results), "started_at": self.started_at,
                "finished_at": self.finished_at}

    def export_snapshot(self):
        with self.lock:
            state = self.snapshot()
            runs = list(self.suite_archive)
            current_belongs = not self.suite_id or (self.active_test or {}).get("suite_id") == self.suite_id
            if self.run_id and current_belongs and not any(r["run_id"] == self.run_id for r in runs):
                runs.append(self._export_run())
            state["results"] = [item for run in runs for item in run["results"]]
            state["run_plans"] = [{k: v for k, v in run.items() if k != "results"} for run in runs]
            state.pop("inflight", None)
            return state

    def _worker(self, cfg):
        state = {"conn": None}
        try:
            while True:
                task = self.q.get()
                if task is None:
                    break
                if self.cancelled:
                    continue
                self._run_task(task, cfg, state)
        finally:
            connection = state.get("conn")
            if connection is not None:
                try:
                    connection.close()
                except OSError:
                    pass
            with self.lock:
                self.workers_left -= 1
                is_last = self.workers_left <= 0
            if is_last:
                self._finish()

    def _realistic_scheduler(self, cfg, tasks):
        """Release each task at its scheduled arrival time."""
        stop = self.stop_event
        try:
            for task in tasks:
                if self.cancelled:
                    break
                delay = (self.started_at + task.get("at", 0.0)) - time.time()
                if delay > 0 and stop.wait(delay):
                    break
                if self.cancelled:
                    break
                with self.lock:
                    if self.cancelled:
                        break
                    self.dispatched += 1
                    self.active += 1
                try:
                    threading.Thread(
                        target=self._realistic_task,
                        args=(task, cfg),
                        name=f"pb-request-{task['seq']}",
                        daemon=True,
                    ).start()
                except Exception:  # noqa: BLE001 - drop the task, keep the run alive
                    with self.lock:
                        self.active -= 1
                    break
        finally:
            with self.lock:
                self.scheduler_done = True
            self._maybe_finish()

    def _realistic_task(self, task, cfg):
        state = {"conn": None}
        try:
            self._run_task(task, cfg, state)
        finally:
            connection = state.get("conn")
            if connection is not None:
                try:
                    connection.close()
                except OSError:
                    pass
            with self.lock:
                self.active -= 1
            self._maybe_finish()

    def _maybe_finish(self):
        with self.lock:
            if not self.running or not self.scheduler_done or self.active > 0:
                return
        self._finish()

    def _new_conn(self, cfg):
        if cfg["scheme"] == "https":
            return http.client.HTTPSConnection(
                cfg["host"],
                cfg["port"],
                timeout=cfg["timeout"],
                context=cfg["ssl_context"],
            )
        return http.client.HTTPConnection(
            cfg["host"], cfg["port"], timeout=cfg["timeout"]
        )

    def _run_task(self, task, cfg, state):
        run_id = self.run_id
        task_id = f"{run_id}-{task['seq']}"
        meta = self.active_test or {}
        info = {
            "id": task_id, "run_id": run_id, "seq": task["seq"],
            "model": task["model"], "level": task["level"],
            "test_index": meta.get("index"), "test_name": meta.get("name"),
            "seed": cfg["seed"], "plan_sha256": self.plan_sha256,
            "max_tokens": task["max_tokens"], "prompt_chars": len(task["prompt"]),
            "prompt_sha256": prompt_hash(task["prompt"]), "started_at": time.time(),
            "arrival_at": task.get("at") if cfg["mode"] == "realistic" else None,
            "stream": cfg["stream"],
            "requested_reasoning_effort": cfg.get("reasoning_effort"),
        }
        with self.lock:
            self.inflight[task_id] = info
        self.emit({"type": "request_started", **info})
        result = {**info, "ok": False, "status": None, "latency_ms": None,
                  "ttft_ms": None, "prompt_tokens": None, "completion_tokens": None,
                  "completion_tokens_estimated": None, "total_tokens": None,
                  "tokens_estimated": False, "tokens_per_s": None,
                  "model_served": None, "request_id": None, "cf_ray": None,
                  "error": None, "error_kind": None, "error_code": None,
                  "preview": "", "finished_at": None, "dispatch_attempts": 0,
                  "dispatch_uncertain": False, "stream_done": None,
                  "response_headers_ms": None, "first_sse_event_ms": None,
                  "first_reasoning_ms": None, "last_output_ms": None,
                  "heartbeat_count": 0, "sse_events": 0}
        payload = {"model": task["model"], "stream": cfg["stream"],
                   "max_tokens": task["max_tokens"],
                   "messages": [{"role": "user", "content": task["prompt"]}]}
        effort = cfg.get("reasoning_effort")
        if task["model"].startswith("local/"):
            payload["think"] = effort == "on"
        elif effort:
            payload["reasoning_effort"] = effort
        result.update(sent_reasoning_effort=None, reasoning_tokens=None,
                      reasoning_verification="not_reported" if effort else "not_requested")

        if cfg["stream"]:
            payload["stream_options"] = {"include_usage": True}
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {cfg['api_key']}",
                   "Accept": "text/event-stream" if cfg["stream"] else "application/json",
                   "Accept-Encoding": "identity", "User-Agent": "proxybench/2.0",
                   "X-SimpleAI-Diagnostics": "reasoning",
                   "Connection": "close"}
        conn = None
        resp = None
        t0 = time.perf_counter()
        try:
            # Fresh connection; never resend an ambiguous POST.
            conn = self._new_conn(cfg)
            state["conn"] = conn
            with self.lock:
                self.conns[task_id] = conn
                if self.cancelled:
                    raise CancelledError()
            result["dispatch_attempts"] = 1
            resp = send_once(conn, cfg["path"], body, headers)
            result["response_headers_ms"] = round((time.perf_counter()-t0)*1000, 1)
            result["status"] = resp.status
            result["request_id"] = resp.getheader("x-request-id") or resp.getheader("x-proxy-request-id")
            result["cf_ray"] = resp.getheader("cf-ray")
            reported_effort = resp.getheader("x-simpleai-reasoning-effort")
            if reported_effort in REASONING_EFFORTS | {"on", "default"}:
                result["sent_reasoning_effort"] = reported_effort
                result["reasoning_verification"] = (
                    "reported" if not effort else "match" if effort == reported_effort else "different"
                )
            if self.cancelled:
                raise CancelledError()
            if 200 <= resp.status < 300:
                content_type = (resp.getheader("content-type") or "").split(";", 1)[0].strip().lower()
                if cfg["stream"]:
                    if content_type != "text/event-stream":
                        raise ResponseFailure("invalid_content_type", "Expected text/event-stream")
                    read_sse(resp, result, lambda: self.cancelled, t0)
                else:
                    read_json_completion(resp, result)
                result["ok"] = True
            else:
                raw = resp.read(65536)
                result["error_kind"], result["error_code"] = classify_http(resp.status, raw)
                # Immediate compute failures carry a safe code even when
                # the FastAPI error body contains only a detail string.
                code=resp.getheader("x-compute-error")
                if isinstance(code,str) and re.fullmatch(r"[a-z0-9_]{1,100}",code):
                    result["error_code"]=code
                result["error"] = error_message(raw, resp.status)
        except ResponseFailure as exc:
            result.update(error_kind=exc.kind, error_code=exc.code, error=str(exc),
                          sse_error_status=exc.status)
        except (CancelledError, TimeoutError) as exc:
            kind = "cancelled" if self.cancelled or isinstance(exc, CancelledError) else "client_idle_timeout"
            result.update(error_kind=kind, error=kind)
        except Exception as exc:
            result.update(error_kind="cancelled" if self.cancelled else "transport_error",
                          error=f"{exc.__class__.__name__}: {exc}"[:400])
        finally:
            if not result["ok"] and result["dispatch_attempts"] and (
                    result["status"] is None or result["error_kind"] in
                    ("transport_error", "client_idle_timeout", "interrupted_stream", "cancelled")):
                result["dispatch_uncertain"] = True
            result["latency_ms"] = round((time.perf_counter()-t0)*1000, 1)
            result["finished_at"] = time.time()
            n = result.get("completion_tokens")
            result["end_to_end_tokens_per_s"] = (round(1000*n/result["latency_ms"], 2)
                if result["ok"] and type(n) is int and result["latency_ms"]>0 else None)
            for k in ("error", "error_code", "preview", "model_served", "request_id", "cf_ray", "finish_reason"):
                if isinstance(result.get(k), str):
                    result[k] = result[k].replace(cfg["api_key"], "[redacted]")[:400]
            if resp is not None:
                try:
                    resp.close()
                except OSError:
                    pass
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
            state["conn"] = None
            with self.lock:
                self.conns.pop(task_id, None)
                self.inflight.pop(task_id, None)
                self.results.append(result)
                self.done += 1
                if result["ok"]:
                    self.ok += 1
                else:
                    self.failed += 1
            self.emit({"type": "request_finished", **result})


# <<<APPEND>>>


class Handler(BaseHTTPRequestHandler):
    server_version = "ProxyBench/1.0"

    def log_message(self, fmt, *args):  # keep the console for run summaries only
        pass

    # -- GET --------------------------------------------------------------
    def do_GET(self):  # noqa: N802
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                self._serve_ui()
            elif path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
            elif path == "/api/config":
                self._send_json(
                    {
                        "base_url": self.server.default_base_url,
                        "models": self.server.models,
                        "levels": [
                            {
                                "id": key,
                                "label": level["label"],
                                "weight": level["weight"],
                                "realistic_weight": level.get(
                                    "realistic_weight", level["weight"]
                                ),
                                "max_tokens": level["max_tokens"],
                                "desc": level["desc"],
                            }
                            for key, level in LEVELS.items()
                        ],
                        "has_env_key": bool(
                            os.environ.get("PROXY_API_KEY", "").strip()
                        ),
                        "max_requests": MAX_REQUESTS,
                    }
                )
            elif path == "/api/state":
                self._send_json(self.server.runner.snapshot())
            elif path == "/api/export":
                if not self._is_local_request():
                    self._send_json({"error": "local requests only"}, 403)
                else:
                    self._send_json(self.server.runner.export_snapshot())
            elif path == "/api/events":
                self._serve_events()
            else:
                self._send_json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # -- POST -------------------------------------------------------------
    def do_POST(self):  # noqa: N802
        if not self._is_local_request():
            self._send_json({"error": "forbidden"}, 403)
            return
        path = urlparse(self.path).path
        try:
            if path == "/api/start":
                self._handle_start()
            elif path == "/api/cancel":
                self._send_json({"cancelled": self.server.runner.cancel()})
            else:
                self._send_json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _handle_start(self):
        content_type = (
            (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        )
        if content_type != "application/json":
            self._send_json({"error": "expected application/json"}, 415)
            return
        try:
            raw = self._read_json()
            has_tests = isinstance(raw, dict) and "tests" in raw
            if has_tests:
                suite_id, entries = self._build_suite(raw, raw["tests"])
            else:
                cfg = build_config(raw, insecure=self.server.insecure)
                run_id = self.server.runner.start(cfg)
        except ConfigError as exc:
            self._send_json({"error": str(exc)}, 400)
            return
        except BusyError as exc:
            self._send_json({"error": str(exc)}, 409)
            return
        except Exception as exc:  # noqa: BLE001
            self._send_json({"error": f"{exc.__class__.__name__}: {exc}"}, 500)
            return

        if has_tests:
            print(
                f"[{suite_id}] suite of {len(entries)} tests: "
                + ", ".join(
                    f"{entry['name']} ({entry['cfg']['mode']} {entry['cfg']['total']})"
                    for entry in entries
                ),
                flush=True,
            )
            self._send_json({"suite_id": suite_id, "tests": len(entries)})
            return

        if cfg["mode"] == "realistic":
            mode = f"realistic over {cfg['duration']:g}s ({cfg['shape']})"
        elif cfg["mode"] == "burst":
            mode = "burst"
        else:
            mode = f"concurrency {cfg['concurrency']}"
        print(
            f"[{run_id}] {cfg['total']} requests, {mode}, "
            f"{len(cfg['models'])} model(s), levels {'/'.join(cfg['levels'])}",
            flush=True,
        )
        self._send_json({"run_id": run_id, "total": cfg["total"]})

    def _build_suite(self, raw, tests_raw):
        if not isinstance(tests_raw, list) or not tests_raw:
            raise ConfigError("A suite needs at least one test.")
        if len(tests_raw) > MAX_SUITE_TESTS:
            raise ConfigError(f"A suite can contain at most {MAX_SUITE_TESTS} tests.")
        base = {key: value for key, value in raw.items() if key != "tests"}
        entries = []
        for index, item in enumerate(tests_raw):
            if not isinstance(item, dict):
                raise ConfigError(f"Test {index + 1}: expected an object.")
            name = str(item.get("name") or "").strip()[:80]
            merged = {
                key: value
                for key, value in {**base, **item}.items()
                if key != "name"
            }
            try:
                cfg = build_config(merged, insecure=self.server.insecure)
            except ConfigError as exc:
                label = f" ({name})" if name else ""
                raise ConfigError(f"Test {index + 1}{label}: {exc}") from exc
            if not name:
                name = default_test_name(cfg)
            entries.append({"name": name, "cfg": cfg, "tasks": make_tasks(cfg)})
        suite_id = self.server.runner.start_suite(entries)
        return suite_id, entries

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            raise ConfigError("Empty request body.")
        if length > 2_000_000:
            raise ConfigError("Request body too large.")
        return json.loads(self.rfile.read(length))

    def _is_local_request(self):
        host = (self.headers.get("Host") or "").strip()
        host_name = host.rsplit(":", 1)[0].strip("[]").lower() if host else ""
        origin = self.headers.get("Origin")
        origin_name = (urlparse(origin).hostname or "").lower() if origin else ""

        if getattr(self.server, "allow_remote", False):
            if origin_name and host_name and origin_name != host_name:
                return False
            return True

        if host_name and host_name not in ("127.0.0.1", "localhost", "::1"):
            return False
        if origin_name and origin_name not in ("127.0.0.1", "localhost", "::1"):
            return False
        return True

    # -- responses --------------------------------------------------------
    def _serve_ui(self):
        try:
            with open(UI_FILE, "rb") as handle:
                body = handle.read()
        except OSError:
            self._send_json(
                {"error": "ui.html is missing next to proxybench.py"}, 500
            )
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, obj, status=200):
        body = json.dumps(obj, separators=(",", ":"), default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _serve_events(self):
        runner = self.server.runner
        channel = runner.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(b"retry: 1500\n\n")
            self.wfile.flush()
            while True:
                try:
                    payload = channel.get(timeout=10)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            runner.unsubscribe(channel)


class AppServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--no-open", action="store_true")
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="skip TLS certificate verification for outbound requests",
    )
    args = parser.parse_args(argv)

    try:
        server = AppServer((args.host, args.port), Handler)
    except OSError as exc:
        print(f"Could not bind {args.host}:{args.port}: {exc}", file=sys.stderr)
        return 1

    server.runner = Runner()
    server.insecure = args.insecure
    server.default_base_url = args.base_url
    server.models = DEFAULT_MODELS
    server.allow_remote = args.host not in ("127.0.0.1", "localhost", "::1")

    display_host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    url = f"http://{display_host}:{args.port}/"
    print(f"ProxyBench   {url}", flush=True)
    print(f"Proxy        {args.base_url}", flush=True)
    print(f"API key      {'loaded from PROXY_API_KEY' if os.environ.get('PROXY_API_KEY', '').strip() else 'enter it in the app'}", flush=True)
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print("warning: bound to a non-loopback address; the key is sent over plain HTTP", flush=True)
    print("Stop with Ctrl+C.", flush=True)

    if not args.no_open:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())




