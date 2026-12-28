"""Inference client, model management, engine health and request queue.

Real curl streaming transport from app-v2, with:
- canonical activity events (connecting -> processing -> thinking -> generating)
- optional separate reasoning stream only when the backend sends it
- per-engine queue and latency-aware health probes with reconnection
- payload built by the adaptive context manager
"""
import json
import re
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from . import activity as A
from . import context as CTX
from . import profiles as prof
from . import routing

HOME = Path.home()
MODELS = {
    "ADAM": "hf:unsloth/Qwen3.5-4B-MTP-GGUF/Qwen3.5-4B-UD-Q4_K_XL.gguf",
    "ORACLE": "hf:magnitudedev/Qwen4-35B-A3B-Magnitude/EQ2/Qwen4-35B-A3B-EQ2-00001-of-00002.gguf",
}
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
MAG = HOME / ".magnitude/bin/magnitude"

# canonical state aliases
IDLE = A.IDLE
RECEIVING = A.RECEIVING
CONNECTING = A.CONNECTING
LOADING = A.LOADING
PROCESSING = A.PROCESSING
THINKING = A.REASONING
GENERATING = A.GENERATING
SEARCHING = A.RESEARCHING
TOOL = A.TOOL
SPEAKING = A.SPEAKING
COMPLETE = A.COMPLETED
CANCELLED = A.CANCELLED
DISCONNECTED = A.DISCONNECTED
ERROR = A.ERROR


class Cancelled(Exception):
    pass


def endpoint(local, target, settings=None):
    local_port, remote_port = 10100, 10101
    if settings:
        try:
            local_port = int(settings.get("local_port", 10100))
            remote_port = int(settings.get("remote_port", 10101))
        except (TypeError, ValueError):
            pass
    return f"http://127.0.0.1:{local_port if local == target else remote_port}"


def api_json(base, path, timeout=3):
    with OPENER.open(base + path, timeout=timeout) as r:
        return json.load(r)


def health(base, timeout=2.0):
    started = time.monotonic()
    try:
        data = api_json(base, "/health", timeout)
        latency = (time.monotonic() - started) * 1000.0
        online = str(data.get("service", "")).startswith("magnitude")
        state = data.get("state") or {}
        hw = state.get("hardware") or {}
        return {"online": online, "latency_ms": round(latency, 1),
                "detail": state.get("_tag") or ("ready" if online else "unexpected reply"),
                "hardware": hw, "version": data.get("version")}
    except Exception as exc:
        return {"online": False, "latency_ms": None, "detail": str(exc)[:160], "hardware": {}}


def online(base, timeout=2.0):
    return health(base, timeout)["online"]


def available_mib():
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except OSError:
        pass
    return 0


def route_for(route, mode, question, settings):
    """Backward-compatible simple routing helper."""
    if route != "Auto":
        return route
    return "ORACLE" if mode == "Deep" or len(question) > settings["auto_threshold"] else "ADAM"


def build_payload(engine, mode, recipe, history, settings, *, context="", score=None,
                  summary="", model_context=None):
    """Build an OpenAI-compatible chat payload using the adaptive context manager."""
    question = history[-1]["content"]
    mode = routing.resolve_mode(mode, recipe, settings, question)
    report = CTX.build_context(engine, mode, recipe, history, settings, context=context,
                               score=score, summary=summary, model_context=model_context)
    p = {"model": MODELS[engine], "messages": report["messages"], "max_tokens": report["max_tokens"],
         "temperature": settings["temperature"], "stream": True,
         "stream_options": {"include_usage": True}}  # verified: Magnitude returns tokens + timings
    if settings.get("efficiency", True) and mode == "Quick":
        p["reasoning_effort"] = "off"
    try:
        top_p = float(settings.get("top_p", 1.0))
        if 0 < top_p < 1.0:
            p["top_p"] = top_p
    except (TypeError, ValueError):
        pass
    if mode == "Quick":
        p["reasoning_effort"] = "off"
    else:
        rb = routing.reasoning_budget(engine, mode, recipe, settings)
        if rb > 0:
            p["reasoning_budget"] = rb
        p["reasoning_effort"] = "medium" if rb >= 512 else "low"
    opts = settings.get("recipe_options", {}).get(recipe, {})
    temp = opts.get("temperature")
    if isinstance(temp, (int, float)):
        p["temperature"] = max(0.0, min(1.0, float(temp)))
    p["_context_report"] = report
    return p


def parse_packet(obj):
    """Parse one SSE JSON object -> (content, reasoning, usage, finish_reason)."""
    if not isinstance(obj, dict):
        return "", "", None, None
    if obj.get("error"):
        err = obj["error"]
        raise RuntimeError(err.get("message", str(err)) if isinstance(err, dict) else str(err))
    choices = obj.get("choices") or []
    data = choices[0] if choices else {}
    d = data.get("delta") or data.get("message") or {}
    content = d.get("content") or ""
    reasoning = d.get("reasoning_content") or d.get("reasoning") or ""
    if isinstance(reasoning, dict):
        reasoning = reasoning.get("content", "") if isinstance(reasoning.get("content"), str) else ""
    return (content if isinstance(content, str) else "",
            reasoning if isinstance(reasoning, str) else "",
            obj.get("usage"), data.get("finish_reason"))


def _extract_state(obj):
    """Read real progress fields if the backend provides them (never invented)."""
    if not isinstance(obj, dict):
        return {}
    out = {}
    for src in (obj, obj.get("state") if isinstance(obj.get("state"), dict) else {}):
        for k in ("message", "detail"):
            if isinstance(src.get(k), str) and src.get(k):
                out["detail"] = src[k][:120]
        pct = src.get("progress")
        if isinstance(pct, (int, float)) and 0 <= pct <= 100:
            out["progress"] = int(pct)
    return out


class Request:
    """One cancellable streaming request. Callbacks run on the worker thread."""

    def __init__(self):
        self.cancel = threading.Event()
        self.lock = threading.Lock()
        self.process = None

    def stop(self):
        self.cancel.set()
        with self.lock:
            if self.process and self.process.poll() is None:
                try:
                    self.process.terminate()
                except OSError:
                    pass

    def check(self):
        if self.cancel.is_set():
            raise Cancelled()

    def run(self, base, payload, timeout, on_text, *, on_state=None, on_reasoning=None, on_progress=None):
        self.check()
        wire = {k: v for k, v in payload.items() if not k.startswith("_")}
        cmd = ["curl", "--noproxy", "*", "-sS", "-N", "--connect-timeout", "5",
               "--max-time", str(timeout), "-H", "Content-Type: application/json",
               "--data-binary", "@-", base + "/inference/v1/chat/completions"]
        text_parts, reasoning_parts = [], []
        usage = None
        timings = None
        finish = None
        started = time.monotonic()
        first = None
        first_reasoning = None
        state = {"processing": False, "thinking": False, "generating": False}

        def emit_state(name, detail=""):
            if on_state:
                try:
                    on_state(name, detail)
                except Exception:
                    pass

        emit_state(CONNECTING, "Connecting to engine")
        with tempfile.TemporaryFile() as err:
            with self.lock:
                self.check()
                p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err)
                self.process = p
            try:
                p.stdin.write(json.dumps(wire).encode())
                p.stdin.close()
                for line in p.stdout:
                    self.check()
                    data = line.decode("utf-8", errors="replace").strip()
                    if data.startswith("data:"):
                        data = data[5:].strip()
                    elif not data.startswith("{"):
                        continue
                    if data == "[DONE]":
                        continue
                    try:
                        obj = json.loads(data)
                    except ValueError:
                        continue
                    prog = _extract_state(obj)
                    if prog and on_progress:
                        try:
                            on_progress(prog)
                        except Exception:
                            pass
                    content, reasoning, u, f = parse_packet(obj)
                    if u:
                        usage = u
                    if isinstance(obj, dict) and isinstance(obj.get("timings"), dict):
                        timings = obj["timings"]
                    if f:
                        finish = f
                    if not state["processing"]:
                        state["processing"] = True
                        emit_state(PROCESSING, "Model is processing the prompt")
                    if reasoning:
                        if first_reasoning is None:
                            first_reasoning = time.monotonic() - started
                        if not state["thinking"]:
                            state["thinking"] = True
                            emit_state(THINKING, "Model is reasoning")
                        reasoning_parts.append(reasoning)
                        if on_reasoning:
                            on_reasoning(reasoning)
                    if content:
                        if first is None:
                            first = time.monotonic() - started
                        if not state["generating"]:
                            state["generating"] = True
                            emit_state(GENERATING, "Writing the answer")
                        text_parts.append(content)
                        on_text(content)
                rc = p.wait()
                self.check()
                if rc:
                    err.seek(0)
                    raise RuntimeError(err.read().decode(errors="replace").strip() or f"HTTP request ended ({rc})")
                full = "".join(text_parts)
                if not full:
                    if reasoning_parts:
                        raise RuntimeError("The model returned reasoning but no final answer text. "
                                           "Try again or increase the output budget.")
                    raise RuntimeError("No answer text returned. Try Quick mode, a shorter prompt, or Warm up local engine.")
                elapsed = time.monotonic() - started
                metrics = {
                    "elapsed_s": round(elapsed, 3),
                    "first_token_s": round(first, 3) if first is not None else None,
                    "first_reasoning_s": round(first_reasoning, 3) if first_reasoning is not None else None,
                    "text_chars": len(full),
                    "reasoning_chars": sum(map(len, reasoning_parts)),
                }
                if isinstance(usage, dict):
                    metrics["prompt_tokens"] = usage.get("prompt_tokens")
                    metrics["completion_tokens"] = usage.get("completion_tokens")
                    details = usage.get("prompt_tokens_details")
                    if isinstance(details, dict):
                        metrics["cached_tokens"] = details.get("cached_tokens")
                if isinstance(timings, dict):
                    for src, dst in (("prompt_ms", "prompt_ms"), ("predicted_ms", "predicted_ms"),
                                     ("prompt_per_second", "prompt_tps"),
                                     ("predicted_per_second", "gen_tps"),
                                     ("cache_n", "cache_n"),
                                     ("time_to_first_token_ms", "backend_ttft_ms")):
                        if isinstance(timings.get(src), (int, float)):
                            metrics[dst] = timings[src]
                return full, usage, finish, first, metrics
            finally:
                if p.poll() is None:
                    p.terminate()
                    try:
                        p.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        p.kill()
                        p.wait()
                p.stdout.close()
                with self.lock:
                    self.process = None


def model_status(engine_name, timeout=15):
    """Real local model state from `magnitude models show`."""
    try:
        r = subprocess.run([str(MAG), "models", "show", MODELS[engine_name]],
                           capture_output=True, text=True, timeout=timeout)
        text = (r.stdout or "") + (r.stderr or "")
        m = re.search(r"Runtime\s+([^\n]+)", text)
        state = m.group(1).strip() if m else "unknown"
        acc = re.search(r"Acceleration\s+([^\n]+)", text)
        return {"runtime": state, "acceleration": acc.group(1).strip() if acc else None,
                "ready": state.startswith("Ready"), "loading": bool(re.search(r"(Loading|Preparing|Compiling)", state))}
    except Exception as exc:
        return {"runtime": "unknown", "ready": False, "loading": False, "error": str(exc)}


def prepare_local(engine, request, notify, warm=False, settings=None, state_cb=None):
    """Start the local Magnitude service and optionally wait for the model."""
    request.check()
    settings = settings or {}
    base = endpoint(engine, engine, settings)
    ram_min = int(settings.get("ram_min_mib", 1200))

    def state(name, detail=""):
        if state_cb:
            try:
                state_cb(name, detail)
            except Exception:
                pass

    if not online(base):
        if available_mib() < ram_min:
            raise RuntimeError(f"Low available RAM ({available_mib()} MiB). Close unused apps before starting the engine.")
        notify("Starting local engine...")
        state(LOADING, "Starting local engine service")
        result = subprocess.run(["systemctl", "--user", "start", "personal-ai-engine.service"],
                                capture_output=True, text=True, timeout=12)
        if result.returncode:
            raise RuntimeError("Cannot start Magnitude: " + result.stderr.strip())
        for _ in range(20):
            request.check()
            if online(base):
                break
            request.cancel.wait(1)
        else:
            raise RuntimeError("Magnitude did not become reachable. See Engine status.")
    if not warm:
        return
    notify("Checking local model...")
    state(LOADING, "Checking local model state")
    status = model_status(engine)
    if status["ready"]:
        state(PROCESSING, "Model ready")
        return
    if available_mib() < ram_min:
        raise RuntimeError(f"Low available RAM ({available_mib()} MiB). Close unused apps before loading.")
    if not status["loading"]:
        r = subprocess.run([str(MAG), "models", "load", MODELS[engine]], capture_output=True, text=True, timeout=25)
        if r.returncode:
            raise RuntimeError(r.stderr.strip() or r.stdout.strip())
    for _ in range(140):
        request.check()
        status = model_status(engine)
        stat = status["runtime"]
        detail = "Local model: " + stat
        notify("Local model: " + stat)
        state(LOADING, detail)
        if status["ready"]:
            return
        if stat.startswith(("Failed", "Stopped because")):
            raise RuntimeError(stat)
        request.cancel.wait(2)
    raise RuntimeError("Model is still loading; try again when ready.")


class EngineStatus:
    """Cached probe results for both engines. Never blocks the UI thread."""

    def __init__(self, local):
        self.local = local
        self.remote = prof.other_assistant(local)
        self.lock = threading.Lock()
        self.data = {
            self.local: {"online": False, "latency_ms": None, "detail": "not checked", "hardware": {}, "checked": 0},
            self.remote: {"online": False, "latency_ms": None, "detail": "not checked", "hardware": {}, "checked": 0},
        }
        self.probing = False

    def probe(self, settings=None, timeout=None):
        settings = settings or {}
        if timeout is None:
            try:
                timeout = min(8, max(1, float(settings.get("connect_timeout", 5))))
            except (TypeError, ValueError):
                timeout = 5.0
        out = {}
        for name in (self.local, self.remote):
            h = health(endpoint(self.local, name, settings), timeout)
            h["checked"] = time.time()
            h["local"] = name == self.local
            out[name] = h
        with self.lock:
            self.data = out
        return out

    def probe_async(self, settings, on_done=None):
        def worker():
            self.probing = True
            try:
                res = self.probe(settings)
                if on_done:
                    try:
                        on_done(res)
                    except Exception:
                        pass
            finally:
                self.probing = False
        t = threading.Thread(target=worker, daemon=True)
        t.start()
        return t

    def snapshot(self):
        with self.lock:
            return {k: dict(v) for k, v in self.data.items()}

    def as_routing_input(self):
        snap = self.snapshot()
        local_ram = available_mib()
        result = {}
        for name, info in snap.items():
            d = dict(info)
            d["local"] = name == self.local
            d["ram_mib"] = local_ram if d["local"] else None
            result[name] = d
        return result


class RequestQueue:
    """Bounds waiting requests per engine. ADAM and ORACLE run independently."""

    def __init__(self, limit=2):
        self.limit = max(1, int(limit))
        self.cond = threading.Condition()
        self.waiting = {"ADAM": 0, "ORACLE": 0}

    def acquire(self, engine, request, timeout=None):
        deadline = time.monotonic() + (timeout if timeout is not None else 3600)
        with self.cond:
            while self.waiting.get(engine, 0) >= self.limit:
                request.check()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(f"{engine} queue is full. Wait for the current request to finish.")
                self.cond.wait(min(0.25, remaining))
            self.waiting[engine] = self.waiting.get(engine, 0) + 1
        return True

    def release(self, engine):
        with self.cond:
            self.waiting[engine] = max(0, self.waiting.get(engine, 1) - 1)
            self.cond.notify_all()


def diagnostics(local, settings=None):
    settings = settings or {}
    lines = []
    for name in ("ADAM", "ORACLE"):
        base = endpoint(local, name, settings)
        h = health(base, 3)
        kind = "this computer" if name == local else "SSH tunnel"
        if h["online"]:
            hw = h.get("hardware", {})
            backend = hw.get("backend") or hw.get("gpuName") or "?"
            lines.append(f"{name}: reachable ({kind}), {h['detail']}, {h['latency_ms']} ms, backend: {backend}, version {h.get('version', '?')}")
        else:
            lines.append(f"{name}: unavailable ({kind}) - {h['detail']}")
    try:
        mem = {l.split(":")[0]: int(l.split()[1]) // 1024 for l in Path("/proc/meminfo").read_text().splitlines()
               if l.split(":")[0] in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree")}
        lines.append(f"RAM available: {mem.get('MemAvailable')} / {mem.get('MemTotal')} MiB")
        lines.append(f"Swap free: {mem.get('SwapFree')} / {mem.get('SwapTotal')} MiB")
    except (OSError, ValueError, IndexError):
        pass
    lines.append("Reachable does not always mean the model is loaded.")
    return "\n".join(lines)
