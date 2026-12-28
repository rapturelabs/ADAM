"""Inference optimization framework: inspect Magnitude, build hardware-aware
plans, measure real effects and make only safe app-level changes.

Does not modify Magnitude system settings, kernel settings or power profiles.
"""
import json
import platform
import shutil
import subprocess
import time
from pathlib import Path

from . import engine as eng
from . import profiles as prof

MAG = Path.home() / ".magnitude/bin/magnitude"


def _run(args, timeout=15):
    if not shutil.which(args[0]) and not Path(args[0]).exists():
        return ""
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return (r.stdout or "") + (r.stderr or "")
    except Exception:
        return ""


def inspect_magnitude(local="ADAM"):
    """Read-only inspection of the installed Magnitude and local hardware."""
    info = {
        "machine": prof.detect_machine(local),
        "hostname": platform.node(),
        "kernel": platform.release(),
        "magnitude_version": None,
        "health": eng.health(eng.endpoint(local, local), 3),
        "hardware_cli": "",
        "status_cli": "",
        "memory_cli": "",
        "devices_cli": "",
        "model_show": {},
        "limits": {},
    }
    version = _run([str(MAG), "--version"], 8).strip().splitlines()
    info["magnitude_version"] = version[0].strip() if version else None
    info["hardware_cli"] = _run([str(MAG), "hardware"], 15)
    info["status_cli"] = _run([str(MAG), "status"], 15)
    info["memory_cli"] = _run([str(MAG), "memory", "show"], 15)
    info["devices_cli"] = _run([str(MAG), "devices", "list"], 15)
    info["model_show"] = model_report(local)
    info["limits"] = parse_hardware(info["hardware_cli"])
    return info


def parse_hardware(text):
    """Parse `magnitude hardware` text for cores, memory and GPU availability."""
    out = {"cores": None, "logical_cpus": None, "ram_mib": None, "gpu": None, "backend": None}
    for line in (text or "").splitlines():
        low = line.lower()
        import re
        m = re.search(r"cpu inference on (\d+) cores?, (\d+) logical", low)
        if m:
            out["cores"], out["logical_cpus"], out["backend"] = int(m.group(1)), int(m.group(2)), "cpu"
        m = re.search(r"(\d+)\s*gb system memory", low)
        if m:
            out["ram_mib"] = int(m.group(1)) * 1024
        if "gpu unavailable" in low:
            out["gpu"] = "unavailable"
        elif "vulkan" in low or "gpu" in low:
            out["gpu"] = out["gpu"] or ("available" if "unavailable" not in low else "unavailable")
    return out


def model_report(engine_name):
    """Read `magnitude models show` for the engine's model (local only)."""
    text = _run([str(MAG), "models", "show", eng.MODELS[engine_name]], 20)
    out = {"raw": text}
    for line in text.splitlines():
        low = line.lower()
        if low.strip().startswith("runtime"):
            out["runtime"] = line.split("Runtime", 1)[-1].strip()
        elif low.strip().startswith("context"):
            out["context"] = line.split("Context", 1)[-1].strip()
        elif low.strip().startswith("acceleration"):
            out["acceleration"] = line.split("Acceleration", 1)[-1].strip()
        elif low.strip().startswith("speed"):
            out["speed"] = line.split("Speed", 1)[-1].strip()
        elif low.strip().startswith("memory"):
            out["memory"] = line.split("Memory", 1)[-1].strip()
        elif low.strip().startswith("drafter"):
            out["drafter"] = line.split("Drafter", 1)[-1].strip()
    return out


def recommendation_plan(local, settings, info=None, health=None):
    """Return a list of concrete, safe recommendations with reasons."""
    info = info or {}
    machine = info.get("machine") or prof.detect_machine(local)
    h = health or info.get("health") or {}
    hw = h.get("hardware", {}) if isinstance(h, dict) else {}
    limits = info.get("limits") or {}
    ram_avail = eng.available_mib()
    recs = []

    backend = hw.get("backend") or limits.get("backend") or "unknown"
    recs.append({"key": "backend", "title": "Inference backend",
                 "value": backend,
                 "detail": "Magnitude reports this backend. Do not change devices without measuring and approval."})
    recs.append({"key": "context", "title": "Context length",
                 "value": f"{settings.get('context_length', 4096)} tokens (model limit {prof.model_context(local)})",
                 "detail": "Keep the smallest context that fits the task. Larger KV cache uses more RAM and slows prompt processing."})
    recs.append({"key": "model_residency", "title": "Model residency",
                 "value": "keep warm" if settings.get("keep_warm", True) else "unload when idle",
                 "detail": "Keeping the local model loaded removes reload time from follow-up questions. Turn off if other apps need RAM."})
    recs.append({"key": "dflash", "title": "DFlash acceleration",
                 "value": (info.get("model_show") or {}).get("acceleration") or "check with magnitude models show",
                 "detail": "Magnitude handles speculative draft decoding. No extra app setting is required."})
    recs.append({"key": "output_budgets", "title": "Adaptive output budgets",
                 "value": f"Quick ADAM {settings.get('quick_adam')} / ORACLE {settings.get('quick_oracle')} tokens",
                 "detail": "Lower output tokens cut total response time. Detailed requests can raise the budget automatically."})
    if ram_avail and ram_avail < int(settings.get("ram_min_mib", 1200)):
        recs.append({"key": "ram", "title": "Low memory",
                     "value": f"{ram_avail} MiB available",
                     "detail": "Close unused apps or route to the remote engine. Loading a model now risks swap thrashing."})
    else:
        recs.append({"key": "ram", "title": "Available RAM",
                     "value": f"{ram_avail} MiB",
                     "detail": "Enough memory for local inference. Keep at least ~1.2 GB free for the desktop and app."})
    swap = _swap_used()
    recs.append({"key": "swap", "title": "Swap usage",
                 "value": f"{swap} MiB used" if swap is not None else "unknown",
                 "detail": "Sustained swap use slows token generation sharply. Reduce context or other memory users if swap grows."})
    recs.append({"key": "threads", "title": "CPU threads",
                 "value": f"{limits.get('cores') or hw.get('cpuPoolCores') or '?'} compute cores / {limits.get('logical_cpus') or hw.get('logicalCpus') or '?'} logical",
                 "detail": "Magnitude schedules its own compute pool. Do not pin or maximise threads blindly; measure first."})
    if hw.get("gpuUnusedReason") and backend == "cpu":
        recs.append({"key": "gpu", "title": "GPU acceleration",
                     "value": "CPU only on this machine",
                     "detail": "The installed Magnitude reports no usable GPU backend here. Vulkan on ORACLE (Rapture) is handled by that machine's profile; do not force unsupported drivers."})
    return recs


def _swap_used():
    try:
        vals = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            name, _, rest = line.partition(":")
            if name in ("SwapTotal", "SwapFree"):
                vals[name] = int(rest.split()[0]) // 1024
        return vals.get("SwapTotal", 0) - vals.get("SwapFree", 0)
    except Exception:
        return None


def plan_text(local, settings, info=None, health=None):
    recs = recommendation_plan(local, settings, info or {}, health)
    lines = []
    for r in recs:
        lines.append(f"- {r['title']}: {r['value']}. {r['detail']}")
    return "\n".join(lines)


def optimization_summary(local, settings, info=None):
    machine = (info or {}).get("machine") or prof.detect_machine(local)
    lines = [
        f"Machine profile: {machine['label']} ({machine['assistant']}) - {machine['os']}",
        f"CPU: {machine['cpu']} ({machine['cores']} cores / {machine['threads']} threads), RAM {machine['ram_mib']} MiB",
        f"Model: {machine['model']}; backend expected: {machine['backend']}",
        f"Magnitude version: {(info or {}).get('magnitude_version') or 'unknown'}",
        "",
    ]
    lines.append(plan_text(local, settings, info))
    return "\n".join(lines)


def warm_local_model(local, settings=None):
    """Load the local model if it is not ready. Safe, reversible, user-approved in UI."""
    settings = settings or {}
    if eng.available_mib() < int(settings.get("ram_min_mib", 1200)):
        raise RuntimeError(f"Low available RAM ({eng.available_mib()} MiB). Not loading the model.")
    req = eng.Request()
    eng.prepare_local(local, req, lambda *_: None, warm=True, settings=settings)
    return model_report(local)


def unload_local_model(local):
    """Stop the active local model (frees RAM). Requires explicit user action."""
    return _run([str(MAG), "models", "stop"], 20).strip()
