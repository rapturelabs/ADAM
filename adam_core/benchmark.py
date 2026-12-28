"""Automatic benchmark tool: TTFT, prompt speed, generation speed, RAM/swap/CPU.

Measures real requests against an OpenAI-compatible Magnitude endpoint.
Stores history in <folder>/benchmarks.json. Standard library only.
"""
import argparse
import json
import os
import time
from pathlib import Path

from . import engine as eng
from .settings import write_json, read_json

DEFAULT_PROMPT = "Explain in two short sentences why a local AI model can work offline."
DEFAULT_MAX_TOKENS = 48


def sample_system():
    """Read RAM, swap and CPU counters from /proc."""
    out = {"ram_total_mib": None, "ram_available_mib": None, "ram_used_mib": None,
           "swap_total_mib": None, "swap_free_mib": None, "swap_used_mib": None,
           "cpu_total": None, "cpu_idle": None}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            key = parts[0].rstrip(":")
            mib = int(parts[1]) // 1024
            if key == "MemTotal":
                out["ram_total_mib"] = mib
            elif key == "MemAvailable":
                out["ram_available_mib"] = mib
            elif key == "SwapTotal":
                out["swap_total_mib"] = mib
            elif key == "SwapFree":
                out["swap_free_mib"] = mib
        if out["ram_available_mib"] is not None and out["ram_total_mib"] is not None:
            out["ram_used_mib"] = out["ram_total_mib"] - out["ram_available_mib"]
        if out["swap_free_mib"] is not None and out["swap_total_mib"] is not None:
            out["swap_used_mib"] = out["swap_total_mib"] - out["swap_free_mib"]
    except (OSError, ValueError, IndexError):
        pass
    try:
        cpu = [int(x) for x in Path("/proc/stat").read_text().splitlines()[0].split()[1:]]
        out["cpu_total"] = sum(cpu)
        out["cpu_idle"] = cpu[3] + (cpu[4] if len(cpu) > 4 else 0)
    except (OSError, ValueError, IndexError):
        pass
    return out


def sample_gpu():
    """GPU usage for Intel/AMD if a sysfs counter exists. None when unavailable."""
    for p in sorted(Path("/sys/class/drm").glob("card*/device/gpu_busy_percent")):
        try:
            return int(p.read_text().strip())
        except (OSError, ValueError):
            pass
    return None


def cpu_pct(before, after):
    if not before or not after:
        return None
    if before.get("cpu_total") is None or after.get("cpu_total") is None:
        return None
    dt = after["cpu_total"] - before["cpu_total"]
    di = after["cpu_idle"] - before["cpu_idle"]
    if dt <= 0:
        return None
    return round(100.0 * (dt - di) / dt, 1)


def model_load_seconds(engine_name, timeout=20):
    """Ask Magnitude how long the model load took when it reports a runtime line."""
    try:
        import subprocess
        r = subprocess.run([str(eng.MAG), "models", "show", eng.MODELS[engine_name]],
                           capture_output=True, text=True, timeout=timeout)
        text = (r.stdout or "") + (r.stderr or "")
        import re
        m = re.search(r"(?:loaded|load(?:ed)? in|Runtime[^\n]*?)(\d+(?:\.\d+)?)\s*s\b", text, re.I)
        if m:
            return round(float(m.group(1)), 2)
        if re.search(r"Runtime\s+Ready\b", text):
            return 0.0  # already loaded; not newly measured
    except Exception:
        pass
    return None


def run_benchmark(local, engine_name, base, settings, *, prompt=DEFAULT_PROMPT,
                  max_tokens=DEFAULT_MAX_TOKENS, timeout=180, warm=True):
    """Run one measured request. Returns a record; never raises for inference errors."""
    started_wall = time.time()
    record = {
        "time": started_wall, "local": local, "engine": engine_name, "base": base,
        "prompt_chars": len(prompt), "max_tokens": max_tokens,
        "ok": False, "error": None,
    }
    before = sample_system()
    gpu_before = sample_gpu()
    request = eng.Request()
    try:
        if engine_name == local:
            load_started = time.monotonic()
            eng.prepare_local(local, request, lambda *_: None, warm=warm, settings=settings)
            record["model_ready_wait_s"] = round(time.monotonic() - load_started, 2)
        payload = {
            "model": eng.MODELS[engine_name],
            "messages": [
                {"role": "system", "content": "Answer briefly and directly."},
                {"role": "user", "content": prompt},
            ],
            "max_tokens": max_tokens, "temperature": 0.0, "stream": True, "reasoning_effort": "off",
            "stream_options": {"include_usage": True},
        }
        load_s = model_load_seconds(engine_name) if engine_name == local else None
        if load_s is not None:
            record["model_load_s"] = load_s
        text, usage, finish, first, metrics = request.run(
            base, payload, timeout, lambda _t: None,
            on_state=None)
        after = sample_system()
        gpu_after = sample_gpu()
        completion = (usage or {}).get("completion_tokens")
        prompt_tokens = (usage or {}).get("prompt_tokens")
        gen_elapsed = None
        if first is not None and metrics["elapsed_s"] > first:
            gen_elapsed = metrics["elapsed_s"] - first
        tps = None
        if completion and gen_elapsed and gen_elapsed > 0:
            tps = round(completion / gen_elapsed, 2)
        elif completion and metrics["elapsed_s"] > 0:
            tps = round(completion / metrics["elapsed_s"], 2)
        prompt_tps = None
        if prompt_tokens and metrics["first_token_s"]:
            prompt_tps = round(prompt_tokens / metrics["first_token_s"], 1) if metrics["first_token_s"] > 0.05 else None
        # Prefer backend-reported timings when available (verified Magnitude field).
        if isinstance(metrics.get("gen_tps"), (int, float)):
            tps = round(metrics["gen_tps"], 2)
        if isinstance(metrics.get("prompt_tps"), (int, float)):
            prompt_tps = round(metrics["prompt_tps"], 1)
        record.update({
            "ok": True,
            "total_s": metrics["elapsed_s"],
            "ttft_s": metrics["first_token_s"],
            "first_reasoning_s": metrics["first_reasoning_s"],
            "output_tokens": completion,
            "prompt_tokens": prompt_tokens,
            "gen_tps": tps,
            "prompt_tps_est": prompt_tps,
            "prompt_ms": metrics.get("prompt_ms"),
            "predicted_ms": metrics.get("predicted_ms"),
            "cached_tokens": metrics.get("cached_tokens"),
            "backend_ttft_ms": metrics.get("backend_ttft_ms"),
            "answer_chars": metrics["text_chars"],
            "finish_reason": finish,
            "usage": usage,
            "ram_used_before_mib": before.get("ram_used_mib"),
            "ram_used_after_mib": after.get("ram_used_mib"),
            "ram_available_after_mib": after.get("ram_available_mib"),
            "swap_used_after_mib": after.get("swap_used_mib"),
            "cpu_pct": cpu_pct(before, after),
            "gpu_pct": gpu_after if gpu_after is not None else None,
            "gpu_pct_before": gpu_before,
        })
    except Exception as exc:
        record["error"] = str(exc)
        after = sample_system()
        record["ram_used_after_mib"] = after.get("ram_used_mib")
        record["swap_used_after_mib"] = after.get("swap_used_mib")
    return record


def _median(values):
    vals = sorted(values)
    n = len(vals)
    if not n:
        return None
    mid = n // 2
    return vals[mid] if n % 2 else (vals[mid - 1] + vals[mid]) / 2.0


def run_trials(local, engine_name, base, settings, *, trials=3, prompt=DEFAULT_PROMPT,
               max_tokens=DEFAULT_MAX_TOKENS, timeout=300, warm=True):
    """Run several measured trials and return (median_record, records).
    The first trial may include model load; later trials are warm. Median
    values are computed over successful trials."""
    records = []
    for i in range(max(1, int(trials))):
        rec = run_benchmark(local, engine_name, base, settings, prompt=prompt,
                            max_tokens=max_tokens, timeout=timeout, warm=warm)
        rec["trial"] = i + 1
        records.append(rec)
    ok = [r for r in records if r.get("ok")]
    if not ok:
        return records[-1], records
    keys = ["ttft_s", "gen_tps", "total_s", "prompt_tps_est", "ram_used_after_mib",
            "ram_available_after_mib", "swap_used_after_mib", "cpu_pct", "gpu_pct"]
    med = dict(ok[0])
    med["trials"] = len(records)
    med["ok_trials"] = len(ok)
    med["median"] = True
    med["time"] = time.time()
    for k in keys:
        vals = [r[k] for r in ok if isinstance(r.get(k), (int, float))]
        if vals:
            med[k] = round(_median(vals), 3)
    med["trial_records"] = records
    return med, records


def load_history(folder):
    path = Path(folder) / "benchmarks.json"
    try:
        data = read_json(path, [])
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_record(folder, record, keep=200):
    history = load_history(folder)
    history.append(record)
    history = history[-keep:]
    write_json(Path(folder) / "benchmarks.json", history)
    return history


def summarize(history, engine_name=None):
    rows = [r for r in history if (engine_name is None or r.get("engine") == engine_name) and r.get("ok")]
    if not rows:
        return None
    def avg(key):
        vals = [r[key] for r in rows if isinstance(r.get(key), (int, float))]
        return round(sum(vals) / len(vals), 2) if vals else None
    return {
        "runs": len(rows),
        "avg_ttft_s": avg("ttft_s"),
        "avg_gen_tps": avg("gen_tps"),
        "avg_total_s": avg("total_s"),
        "avg_ram_used_mib": avg("ram_used_after_mib"),
        "avg_cpu_pct": avg("cpu_pct"),
        "latest": rows[-1],
    }


def format_history(history, limit=20):
    lines = ["time                 engine  TTFT(s)  tok/s   total(s)  RAM(MiB)  CPU%   note"]
    for r in history[-limit:]:
        t = time.strftime("%Y-%m-%d %H:%M", time.localtime(r.get("time", 0)))
        if r.get("ok"):
            lines.append("{:<20} {:<7} {:<8} {:<7} {:<9} {:<9} {:<6} {}".format(
                t, r.get("engine", "?"),
                f"{r.get('ttft_s'):.2f}" if r.get("ttft_s") is not None else "-",
                f"{r.get('gen_tps'):.2f}" if r.get("gen_tps") is not None else "-",
                f"{r.get('total_s'):.2f}" if r.get("total_s") is not None else "-",
                r.get("ram_used_after_mib") if r.get("ram_used_after_mib") is not None else "-",
                r.get("cpu_pct") if r.get("cpu_pct") is not None else "-",
                "tokens=" + str(r.get("output_tokens"))))
        else:
            lines.append(f"{t:<20} {r.get('engine', '?'):<7} FAILED: {r.get('error')}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="ADAM/ORACLE inference benchmark")
    parser.add_argument("--local", choices=("ADAM", "ORACLE"), default="ADAM")
    parser.add_argument("--engine", choices=("ADAM", "ORACLE"), default=None)
    parser.add_argument("--folder", default=None, help="state folder (default: this assistant's folder)")
    parser.add_argument("--tokens", type=int, default=DEFAULT_MAX_TOKENS)
    parser.add_argument("--prompt", default=DEFAULT_PROMPT)
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--trials", type=int, default=1, help="run N trials and store median")
    parser.add_argument("--history", action="store_true", help="show history and exit")
    args = parser.parse_args(argv)
    folder = Path(args.folder) if args.folder else Eng_folder(args.local)
    if args.history:
        print(format_history(load_history(folder)))
        return 0
    engine_name = args.engine or args.local
    base = eng.endpoint(args.local, engine_name)
    settings = {"connect_timeout": 5, "timeout": args.timeout}
    from .settings import load_state
    try:
        settings = load_state(folder)["settings"]
    except Exception:
        pass
    if args.trials > 1:
        rec, records = run_trials(args.local, engine_name, base, settings, trials=args.trials,
                                  prompt=args.prompt, max_tokens=args.tokens, timeout=args.timeout)
        for r in records:
            save_record(folder, r)
    else:
        rec = run_benchmark(args.local, engine_name, base, settings, prompt=args.prompt,
                            max_tokens=args.tokens, timeout=args.timeout)
    save_record(folder, rec)
    print(json.dumps(rec, indent=2, ensure_ascii=False))
    return 0 if rec.get("ok") else 1


def Eng_folder(local):
    return Path.home() / ".local" / "share" / (local.lower() + "-native")


if __name__ == "__main__":
    raise SystemExit(main())
