"""Model routing: availability, RAM, latency and task complexity aware.

No invented measurements: callers supply real engine state (online, latency,
free RAM). Routing reasons are plain strings for the status line.
"""
import re

COMPLEX_HINTS = (
    "prove", "derive", "compare", "contrast", "analyze", "analyse", "architecture",
    "design", "trade-off", "tradeoff", "step by step", "debug", "refactor", "optimi",
    "plan", "strategy", "research", "why does", "explain how", "evaluate", "review",
    "summarize the following", "write a detailed", "multi-step", "algorithm",
)
SIMPLE_HINTS = (
    "hello", "hi", "hiya", "thanks", "thank you", "what time", "calculate", "define",
    "translate", "short", "fix this typo", "remind me",
)
CODE_HINTS = ("def ", "class ", "function", "traceback", "error:", "exception", "sql", "regex", "stack trace", "segfault")


def complexity_score(question, mode="Quick", recipe="Efficient"):
    """Heuristic 0..10 score. Uses only visible task properties."""
    q = (question or "").strip()
    low = q.lower()
    score = 0
    n = len(q)
    if n > 3000:
        score += 4
    elif n > 1400:
        score += 3
    elif n > 600:
        score += 2
    elif n > 350:
        score += 1
    score += sum(2 for h in COMPLEX_HINTS if h in low)
    if any(h in low for h in SIMPLE_HINTS) and n < 400:
        score -= 2
    if any(h in low for h in CODE_HINTS) and n > 200:
        score += 1
    if mode == "Deep":
        score += 3
    if recipe in ("Deep reasoning", "Research", "Planning"):
        score += 2
    elif recipe in ("Efficient", "Everyday conversation", "Cooking", "Fitness", "Nutrition"):
        score -= 1
    return max(0, min(10, score))


def resolve_mode(mode, recipe, settings, question=""):
    """Resolve Auto mode from the recipe, then from task complexity."""
    if mode in ("Quick", "Deep"):
        return mode
    opts = {}
    if isinstance(settings, dict):
        opts = settings.get("recipe_options", {}).get(recipe, {}) or {}
    m = opts.get("mode", "Auto")
    if m in ("Quick", "Deep"):
        return m
    score = complexity_score(question, "Quick", recipe)
    return "Deep" if score >= 5 or len(question or "") > 1200 else "Quick"


def decide(route, mode, question, settings, engines, forced_fallback=False, interaction=None):
    """Pick an engine using task complexity, latency, context length, reasoning,
    engine readiness, workload and available resources.

    engines: {"ADAM": {"online": bool, "latency_ms": float|None, "ram_mib": int|None,
                       "local": bool, "ready": bool, "loading": bool,
                       "workload": int, "queued": int}, "ORACLE": {...}}
    interaction: "voice" prefers the fast local engine for short spoken requests.
    Returns dict(engine, requested, reason, fallback, score, mode).
    """
    engines = engines or {}
    recipe_name = settings.get("recipe", "Efficient") if isinstance(settings, dict) else "Efficient"
    mode = resolve_mode(mode, recipe_name, settings, question)
    def info(name):
        e = engines.get(name) or {}
        return {"online": bool(e.get("online")), "latency_ms": e.get("latency_ms"),
                "ram_mib": e.get("ram_mib"), "local": bool(e.get("local")),
                "ready": e.get("ready"), "loading": bool(e.get("loading")),
                "workload": int(e.get("workload") or 0), "queued": int(e.get("queued") or 0)}

    score = complexity_score(question, mode, recipe_name)
    local_name = next((n for n, e in engines.items() if e.get("local")), "ADAM")
    remote_name = "ORACLE" if local_name == "ADAM" else "ADAM"
    local, remote = info(local_name), info(remote_name)
    try:
        ram_min = int(settings.get("ram_min_mib", 1200))
    except (TypeError, ValueError):
        ram_min = 1200
    try:
        threshold = int(settings.get("auto_threshold", 350))
    except (TypeError, ValueError):
        threshold = 350
    reason = ""
    requested = route
    preferred = None
    qlen = len(question or "")
    voice = str(interaction or "").lower() in ("voice", "spoken", "hands_free")
    context_len = None
    if isinstance(settings, dict):
        try:
            context_len = int(settings.get("context_length", 0)) or None
        except (TypeError, ValueError):
            context_len = None
    # Context length: a request that needs more context than the local window
    # is a reason to prefer ORACLE when it is healthy.
    context_pressure = bool(context_len and len(question or "") > 0 and
                            (qlen > context_len * 1.5 or context_len > 8192))
    complexity_oracle = (mode == "Deep" or score >= 5 or qlen > threshold or context_pressure)
    if voice:
        # Short spoken commands/conversation go to the fast local engine.
        if qlen < 220 and score < 5 and mode != "Deep":
            complexity_oracle = False

    if route in ("ADAM", "ORACLE"):
        preferred = route
        reason = f"{route} selected by user"
    else:
        opts = settings.get("recipe_options", {}).get(settings.get("recipe", ""), {})
        r_route = opts.get("route", "Auto")
        if r_route in ("ADAM", "ORACLE"):
            preferred = r_route
            reason = f"{settings.get('recipe')} recipe prefers {preferred}"
        elif complexity_oracle:
            preferred = "ORACLE"
            if mode == "Deep":
                reason = "deep reasoning"
            elif context_pressure:
                reason = "long context requirement"
            elif score >= 5:
                reason = "complex task"
            else:
                reason = "long prompt"
        else:
            preferred = local_name
            reason = "simple voice request" if voice and score <= 2 else (
                "simple task" if score <= 1 else "moderate task")

        # Workload-aware: avoid sending to a busy engine when the other is idle.
        if preferred in ("ADAM", "ORACLE"):
            p = info(preferred)
            other_name = "ORACLE" if preferred == "ADAM" else "ADAM"
            o = info(other_name)
            if o.get("online") and (o.get("ready") is None or o.get("ready")):
                if p.get("workload", 0) + p.get("queued", 0) >= 2 and (o.get("workload", 0) + o.get("queued", 0)) == 0:
                    preferred = other_name
                    reason = f"{other_name} is idle while {p.get('local') and local_name or 'the preferred engine'} is busy"
                elif p.get("loading") and not o.get("loading"):
                    preferred = other_name
                    reason = f"{other_name} is ready while preferred model is loading"

        # Latency-aware: a slow remote link should not win for simple tasks.
        if preferred == remote_name and settings.get("prefer_latency", True) and score < 6 and mode != "Deep" and not voice:
            rl, ll = remote.get("latency_ms"), local.get("latency_ms")
            if rl is not None and ll is not None and ll > 0 and rl > max(250.0, ll * 4):
                preferred = local_name
                reason = "remote link is slow; using local engine"

        # RAM-aware: if local model cannot load safely, use reachable remote.
        if preferred == local_name and local.get("ram_mib") is not None and local["ram_mib"] < ram_min:
            if remote.get("online"):
                preferred = remote_name
                reason = "low local RAM; using remote engine"

        # Readiness: prefer a ready engine when the preferred one is down/loading
        # (fallback below also handles offline).
        if preferred == "ADAM" and local.get("online") and local.get("ready") is False and remote.get("online") and remote.get("ready"):
            preferred = "ORACLE"
            reason = "ADAM model is not ready; using ready ORACLE"

    chosen = preferred
    fallback = False
    target = info(chosen) if chosen in ("ADAM", "ORACLE") else {"online": False}
    if not target.get("online") and bool(settings.get("fallback", True)):
        other = "ORACLE" if chosen == "ADAM" else "ADAM"
        if info(other).get("online"):
            chosen = other
            fallback = True
            reason += f"; {preferred} unavailable, fallback to {other}"

    # Respect an explicit user choice when it is online (fallback only if offline).
    if requested in ("ADAM", "ORACLE") and info(requested).get("online"):
        chosen, fallback = requested, False
        reason = f"{requested} selected by user"

    return {
        "engine": chosen,
        "requested": requested,
        "reason": reason,
        "fallback": fallback,
        "score": score,
        "mode": mode,
        "interaction": "voice" if voice else "chat",
    }


def output_budget(engine, mode, recipe, settings, score=None, question=""):
    """Adaptive output token budget. Efficiency mode keeps answers tight."""
    mode = resolve_mode(mode, recipe, settings, question)
    key = ("quick_" if mode == "Quick" else "deep_") + engine.lower()
    try:
        base = int(settings.get(key, 160 if mode == "Quick" else 320))
    except (TypeError, ValueError):
        base = 160 if mode == "Quick" else 320
    opts = settings.get("recipe_options", {}).get(recipe, {})
    if settings.get("efficiency", True):
        if mode == "Quick":
            base = min(base, 512)
        # small tasks do not need the full deep budget
        if score is not None and score <= 2 and mode == "Deep":
            base = max(96, int(base * 0.6))
    # Detailed-request boost: allow longer answers when the task clearly asks.
    if settings.get("long_answer_boost", True) and mode in ("Quick", "Deep"):
        low = (question or "").lower()
        boost = 0
        if any(h in low for h in ("comprehensive", "complete guide", "full guide", "essay", "in depth", "in-depth")):
            boost = 1280 if mode == "Deep" else 512
        elif any(h in low for h in ("in detail", "detailed", "step by step", "long answer", "write a full",
                                    "report", "manual", "document", "full plan")):
            boost = 1024 if mode == "Deep" else 384
        if boost and (mode == "Deep" or len(question or "") > 30):
            base = max(base, boost)
    if opts.get("max_output"):
        base = max(base, int(opts["max_output"]))
    try:
        max_allowed = max(64, int(settings.get("context_length", 4096)) // 2)
    except (TypeError, ValueError):
        max_allowed = 2048
    return max(32, min(2048, max_allowed, base))


def reasoning_budget(engine, mode, recipe, settings):
    """Reasoning token budget. Quick + Efficient never asks for extended thinking."""
    mode = resolve_mode(mode, recipe, settings)
    if mode == "Quick":
        return 0
    opts = settings.get("recipe_options", {}).get(recipe, {})
    budget = opts.get("reasoning_budget", 0)
    try:
        budget = int(budget)
    except (TypeError, ValueError):
        budget = 0
    try:
        global_budget = int(settings.get("reasoning_budget", 0))
    except (TypeError, ValueError):
        global_budget = 0
    if global_budget > 0:
        budget = global_budget if budget == 0 else min(budget, global_budget)
    if budget > 0:
        budget = max(64, min(4096, budget))
    return budget
