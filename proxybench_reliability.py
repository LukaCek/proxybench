"""Dependency-free deterministic workloads and strict text-completion validation."""
from __future__ import annotations
import hashlib
import json
import time
from collections import Counter

MAX_EVENT = 256 * 1024
MAX_BODY = 8 * 1024 * 1024
WORKLOAD_VERSION = 1
DEFAULT_SEED = 42


class ResponseFailure(Exception):
    def __init__(self, kind, message=None, *, code=None, status=None):
        super().__init__(message or kind)
        self.kind, self.code, self.status = kind, code, status


def parse_seed(value):
    if value is None or value == "":
        return DEFAULT_SEED
    if type(value) is int:
        seed = value
    elif isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 10:
        seed = int(value)
    else:
        raise ValueError("Seed must be an integer from 0 to 4294967295")
    if not 0 <= seed <= 2**32-1:
        raise ValueError("Seed must be an integer from 0 to 4294967295")
    return seed


def prompt_hash(prompt):
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def public_config(cfg):
    fields = ("models", "levels", "mix", "assignment", "mode", "duration", "shape",
              "total", "concurrency", "max_tokens", "timeout", "stream", "seed", "reasoning_effort")
    return {"workload_version": WORKLOAD_VERSION, **{k: cfg[k] for k in fields if k in cfg}}


def plan_hash(cfg, plan):
    body = {"config": public_config(cfg), "plan": plan}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def count(value):
    return value if type(value) is int and 0 <= value <= 100_000_000 else None


def apply_usage(result, usage, content, timings=None):
    usage = usage if isinstance(usage, dict) else {}
    timings = timings if isinstance(timings, dict) else {}
    result["usage_warning"] = None
    for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
        result[k] = count(usage.get(k))
    details = usage.get("completion_tokens_details", usage.get("output_tokens_details"))
    reasoning = count(details.get("reasoning_tokens")) if isinstance(details, dict) else None
    completion = result["completion_tokens"]
    result["reasoning_tokens"] = reasoning if completion is None or reasoning is None or reasoning <= completion else None
    if content.strip() and result["completion_tokens"] == 0:
        result["completion_tokens"] = None
        result["usage_warning"] = "zero_completion_tokens_with_output"
    result["usage_source"] = "provider_usage" if result["completion_tokens"] is not None else None
    predicted = count(timings.get("predicted_n"))
    if result["completion_tokens"] is None and predicted is not None and (predicted or not content.strip()):
        result["completion_tokens"] = predicted
        result["usage_source"] = "backend_timings"
    if result["prompt_tokens"] is None:
        result["prompt_tokens"] = count(timings.get("prompt_n"))
    for key, source in (("prompt_ms", "prompt_ms"), ("generation_ms", "predicted_ms")):
        v = timings.get(source)
        if type(v) in (float, int) and 0 <= v <= 86_400_000:
            result[key] = v
    result["tokens_estimated"] = result["completion_tokens"] is None and bool(content.strip())
    result["completion_tokens_estimated"] = max(1, round(len(content)/4)) if result["tokens_estimated"] else None
    n = result["completion_tokens"]
    gen = result.get("generation_ms")
    result["tokens_per_s"] = None
    result["tokens_per_s_source"] = None
    if n is not None and gen and (result["usage_source"] == "backend_timings" or predicted == n):
        result["tokens_per_s"] = round(n * 1000 / gen, 2)
        result["tokens_per_s_source"] = "backend_timings"


def elapsed(t0):
    return round((time.perf_counter()-t0)*1000, 1)


def error_event(value, fallback="upstream_error"):
    if isinstance(value, dict):
        code = value.get("code") or value.get("type") or fallback
        if not isinstance(code, (str, int)):
            code = fallback
        status = value.get("status")
        status = status if type(status) is int and 400 <= status <= 599 else None
        message = value.get("message") or str(code)
        return ResponseFailure("sse_error", str(message)[:400], code=str(code)[:100], status=status)
    return ResponseFailure("sse_error", str(value)[:400], code=fallback)


def read_sse(resp, result, cancelled, t0):
    """Complete SSE frames, mandatory DONE, nonempty visible text. No retries."""
    content, fields = [], []
    event_name = ""
    size = total = 0
    usage, timings = {}, {}
    result.update(stream_done=False, heartbeat_count=0, sse_events=0, finish_reason=None)
    try:
        while True:
            if cancelled():
                raise ResponseFailure("cancelled")
            raw = resp.readline(MAX_EVENT+1)
            if not raw:
                raise ResponseFailure("interrupted_stream", "SSE ended without [DONE]")
            total += len(raw)
            size += len(raw)
            if len(raw) > MAX_EVENT or size > MAX_EVENT or total > MAX_BODY:
                raise ResponseFailure("response_too_large")
            if not raw.endswith(b"\n"):
                raise ResponseFailure("interrupted_stream", "Incomplete SSE line")
            line = raw.rstrip(b"\r\n")
            if line.startswith(b":"):
                result["heartbeat_count"] += 1
                continue
            if line:
                key, sep, value = line.partition(b":")
                if sep and value.startswith(b" "):
                    value = value[1:]
                if key == b"data":
                    fields.append(value)
                elif key == b"event":
                    event_name = value.decode("utf-8", "replace")
                continue
            size = 0
            data = b"\n".join(fields)
            fields = []
            named_error = event_name == "error"
            event_name = ""
            if not data and not named_error:
                continue
            if data.strip() == b"[DONE]" and not named_error:
                result["stream_done"] = True
                break
            if result.get("first_sse_event_ms") is None:
                result["first_sse_event_ms"] = elapsed(t0)
            result["sse_events"] += 1
            try:
                obj = json.loads(data)
            except (ValueError, UnicodeError) as exc:
                raise ResponseFailure("sse_error" if named_error else "invalid_sse", "Invalid SSE JSON") from exc
            if not isinstance(obj, dict):
                raise ResponseFailure("invalid_sse", "SSE data is not an object")
            if named_error or obj.get("error") is not None:
                raise error_event(obj.get("error", obj))
            if isinstance(obj.get("model"), str):
                result["model_served"] = obj["model"]
            if isinstance(obj.get("usage"), dict):
                usage.update(obj["usage"])
            if isinstance(obj.get("timings"), dict):
                timings.update(obj["timings"])
            choices = obj.get("choices")
            if not isinstance(choices, list) or not choices and not (obj.get("usage") or obj.get("timings")):
                raise ResponseFailure("invalid_sse", "Missing choices or usage")
            for choice in choices:
                if not isinstance(choice, dict):
                    raise ResponseFailure("invalid_sse", "Invalid choice")
                if choice.get("index", 0) != 0:
                    continue
                if choice.get("finish_reason") is not None:
                    result["finish_reason"] = choice["finish_reason"]
                delta = choice.get("delta", {})
                if not isinstance(delta, dict):
                    raise ResponseFailure("invalid_sse", "Invalid delta")
                reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                if isinstance(reasoning, str) and reasoning and result.get("first_reasoning_ms") is None:
                    result["first_reasoning_ms"] = elapsed(t0)
                piece = delta.get("content")
                if isinstance(piece, str) and piece:
                    if result.get("ttft_ms") is None:
                        result["ttft_ms"] = elapsed(t0)
                    result["last_output_ms"] = elapsed(t0)
                    content.append(piece)
        if not "".join(content).strip():
            raise ResponseFailure("empty_response", "No visible assistant output")
    finally:
        output = "".join(content)
        result["preview"] = " ".join(output.split())[:400]
        result["output_chars"] = len(output)
        apply_usage(result, usage, output, timings)


def read_json_completion(resp, result):
    raw = resp.read(MAX_BODY+1)
    if len(raw) > MAX_BODY:
        raise ResponseFailure("response_too_large")
    try:
        obj = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise ResponseFailure("invalid_json") from exc
    if not isinstance(obj, dict):
        raise ResponseFailure("invalid_json", "Response is not an object")
    if obj.get("error") is not None:
        e = error_event(obj["error"])
        raise ResponseFailure("response_error", str(e), code=e.code, status=e.status)
    choices = obj.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ResponseFailure("empty_response", "Missing choices")
    message = choices[0].get("message")
    if not isinstance(message, dict):
        raise ResponseFailure("invalid_json", "Invalid assistant message")
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(p["text"] for p in content if isinstance(p, dict) and isinstance(p.get("text"), str))
    if not isinstance(content, str) or not content.strip():
        raise ResponseFailure("empty_response", "No visible assistant output")
    result.update(model_served=obj.get("model") if isinstance(obj.get("model"), str) else None,
                  finish_reason=choices[0].get("finish_reason"), preview=" ".join(content.split())[:400],
                  output_chars=len(content))
    apply_usage(result, obj.get("usage"), content, obj.get("timings"))


def classify_http(status, raw):
    text = raw.decode("utf-8", "replace").lower()
    code = None
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            error = obj.get("error")
            if isinstance(error, dict) and isinstance(error.get("code"), (int, str)):
                code = str(error["code"])[:100]
    except (ValueError, TypeError):
        pass
    if status == 524:
        return "edge_timeout", code
    if status == 503 and "queue" in text:
        return ("queue_full" if "full" in text else "queue_timeout" if "timeout" in text else "queue_error"), code
    if status == 504:
        return "gateway_timeout", code
    if status == 502:
        return "bad_gateway", code
    if status == 429:
        return "rate_limited", code
    return "http_error", code


def send_once(conn, path, body, headers):
    conn.request("POST", path, body=body, headers=headers)
    return conn.getresponse()


def summarize(results, duration):
    ok = [r for r in results if r.get("ok")]
    actual = [r["completion_tokens"] for r in ok if count(r.get("completion_tokens")) is not None]
    estimates = [r["completion_tokens_estimated"] for r in ok if count(r.get("completion_tokens_estimated")) is not None]
    return {"completion_tokens": sum(actual) if actual else None,
            "completion_tokens_estimated": sum(estimates) if estimates else None,
            "actual_usage_requests": len(actual), "estimated_usage_requests": len(estimates),
            "tokens_per_s": sum(actual)/duration if actual and duration>0 else None,
            "goodput_rps": len(ok)/duration if duration>0 else None,
            "errors_by_kind": dict(Counter(r.get("error_kind") or "unknown" for r in results if not r.get("ok")))}
