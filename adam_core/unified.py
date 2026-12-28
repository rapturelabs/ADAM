"""Unified inference architecture helpers for ADAM and ORACLE.

Adds connection health tracking with controlled backoff, model readiness and
workload snapshots, request tracking/cancellation, and clear engine
attribution. Pure standard library; no network access by itself.
"""
import threading
import time

ENGINE_MODELS = {
    "ADAM": {"model": "Qwen 3.5 4B UD-Q4_K_XL", "hardware": "Eden (local)",
             "label": "ADAM · Qwen 3.5 4B · Eden"},
    "ORACLE": {"model": "Qwen 4 35B-A3B EQ2", "hardware": "Rapture (SSH tunnel)",
               "label": "ORACLE · Qwen 4 35B-A3B · Rapture"},
}

MAX_BACKOFF = 30.0
BASE_BACKOFF = 0.5


def attribution(engine, via=None):
    """Short text that says which engine made a response and how it was reached."""
    e = "ORACLE" if engine == "ORACLE" else "ADAM"
    info = ENGINE_MODELS[e]
    text = f"{e} · {info['model']} · {info['hardware']}"
    if via == "local":
        text += " · local"
    elif via == "remote":
        text += " · remote tunnel"
    return text


def engine_label(engine):
    return ENGINE_MODELS.get("ORACLE" if engine == "ORACLE" else "ADAM")["label"]


class ConnectionMonitor:
    """Per-engine connection state with exponential backoff, thread-safe.

    probe(name) must return a health dict (online, latency_ms, detail, ready,
    loading, workload). The monitor never probes the network itself so it can
    be fully tested with injected probes and time.
    """

    def __init__(self, probe=None, *, base=BASE_BACKOFF, cap=MAX_BACKOFF, now=time.monotonic):
        self.probe_fn = probe
        self.base = base
        self.cap = cap
        self.now = now
        self.lock = threading.RLock()
        self._state = {}
        for name in ("ADAM", "ORACLE"):
            self._state[name] = {
                "state": "unknown", "online": False, "failures": 0, "backoff": 0.0,
                "next_attempt": 0.0, "last_checked": 0.0, "latency_ms": None,
                "detail": "not checked", "ready": False, "loading": False,
                "workload": 0, "queued": 0, "checking": False, "hardware": {},
            }

    def snapshot(self, name=None):
        with self.lock:
            if name:
                return dict(self._state.get(name, {}))
            return {k: dict(v) for k, v in self._state.items()}

    def as_routing_input(self):
        snap = self.snapshot()
        out = {}
        for name, s in snap.items():
            out[name] = {
                "online": bool(s["online"]), "latency_ms": s["latency_ms"],
                "ram_mib": None, "local": name == "ADAM",
                "ready": bool(s["ready"]), "loading": bool(s["loading"]),
                "workload": s["workload"], "queued": s["queued"],
                "health": s["state"],
            }
        return out

    def record(self, name, health, *, now=None):
        """Store a real probe result and update backoff."""
        if name not in self._state:
            return None
        t = self.now() if now is None else float(now)
        health = health if isinstance(health, dict) else {}
        online = bool(health.get("online"))
        with self.lock:
            s = self._state[name]
            was_online = bool(s["online"])
            s["last_checked"] = t
            s["checking"] = False
            s["detail"] = str(health.get("detail", ""))[:160]
            s["latency_ms"] = health.get("latency_ms")
            s["hardware"] = health.get("hardware") or {}
            s["online"] = online
            s["ready"] = bool(health.get("ready", online and not health.get("loading")))
            s["loading"] = bool(health.get("loading", False))
            if "workload" in health:
                s["workload"] = int(health.get("workload") or 0)
            if online:
                s["state"] = "loading" if s["loading"] else "online"
                s["failures"] = 0
                s["backoff"] = 0.0
                s["next_attempt"] = t
            else:
                s["state"] = "offline"
                s["failures"] += 1
                s["backoff"] = min(self.cap, self.base * (2 ** (s["failures"] - 1)))
                s["next_attempt"] = t + s["backoff"]
                if was_online:
                    s["ready"] = False
            return dict(s)

    def set_workload(self, name, running=0, queued=0):
        with self.lock:
            s = self._state.get(name)
            if s is not None:
                s["workload"] = max(0, int(running))
                s["queued"] = max(0, int(queued))

    def should_probe(self, name, now=None):
        if name not in self._state:
            return False
        t = self.now() if now is None else float(now)
        with self.lock:
            s = self._state[name]
            return (not s["checking"]) and t >= s["next_attempt"]

    def due(self, now=None):
        t = self.now() if now is None else float(now)
        with self.lock:
            return [n for n, s in self._state.items()
                    if not s["checking"] and t >= s["next_attempt"] and s["state"] != "online"]

    def async_probe(self, name, callback=None, settings=None):
        """Probe one engine in a worker thread through the injected probe."""
        if not self.probe_fn or name not in self._state:
            return None
        t = self.now()
        with self.lock:
            s = self._state[name]
            if s["checking"]:
                return None
            s["checking"] = True
            s["state"] = "connecting" if not s["online"] else s["state"]
        def worker():
            try:
                health = self.probe_fn(name, settings)
            except Exception as exc:
                health = {"online": False, "detail": str(exc)[:160]}
            self.record(name, health)
            if callback:
                try:
                    callback(name, dict(health))
                except Exception:
                    pass
        th = threading.Thread(target=worker, name=f"probe-{name}", daemon=True)
        th.start()
        return th

    def probe_due(self, settings=None, callback=None):
        threads = []
        for name in self.due():
            th = self.async_probe(name, callback=callback, settings=settings)
            if th:
                threads.append(th)
        return threads


class RequestRegistry:
    """Track every active request so the app can list and cancel them safely."""

    def __init__(self):
        self.lock = threading.RLock()
        self._items = {}
        self._seq = 0
        self._cancelled = set()

    def register(self, engine, kind="chat", request=None):
        with self.lock:
            self._seq += 1
            rid = f"{engine.lower()}-{self._seq}"
            self._items[rid] = {"id": rid, "engine": engine, "kind": kind,
                                "request": request, "started": time.time(),
                                "engine_label": engine_label(engine)}
            return rid

    def update(self, rid, **fields):
        with self.lock:
            item = self._items.get(rid)
            if item is not None:
                item.update(fields)
            return item

    def finish(self, rid):
        with self.lock:
            self._cancelled.discard(rid)
            return self._items.pop(rid, None)

    def cancel(self, rid):
        with self.lock:
            item = self._items.get(rid)
            if not item:
                return False
            self._cancelled.add(rid)
            req = item.get("request")
            if req is not None and hasattr(req, "stop"):
                req.stop()
        return True

    def cancel_all(self):
        with self.lock:
            rids = list(self._items)
        return sum(1 for rid in rids if self.cancel(rid))

    def list(self):
        with self.lock:
            return [{k: v for k, v in item.items() if k != "request"} for item in self._items.values()]

    def is_cancelled(self, rid):
        with self.lock:
            return rid in self._cancelled


def readiness(health):
    """Classify a health record: ready, loading, offline or busy."""
    if not isinstance(health, dict) or not health.get("online"):
        return "offline"
    if health.get("loading"):
        return "loading"
    if health.get("ready") is False:
        return "not_ready"
    workload = health.get("workload") or 0
    queued = health.get("queued") or 0
    if workload + queued >= 2:
        return "busy"
    return "ready"
