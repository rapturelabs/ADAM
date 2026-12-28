"""Consolidated cross-device verification workflow.

Safe checks run locally with temporary profiles only. Remote inference checks
require explicit approval flags and never run automatically.
"""
import base64
import tempfile
import time
import wave
from pathlib import Path

from . import __version__, backup as BK, engine as E, knowledge as K, reliability as REL
from . import routing as R, settings as S, sync as SYNC, sync_peer as SYNCP
from . import wake as WAKE
from .memory import MemoryStore


def _check(name, ok, detail="", **extra):
    out = {"name": name, "ok": bool(ok), "detail": str(detail)}
    out.update(extra)
    return out


def _safe_sync_check():
    """Two local profiles over loopback HTTP: convergence, conflict, offline recovery, deletion."""
    checks = []
    with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
        states, mems, knows, engines, servers = [], [], [], [], []
        for folder in (a, b):
            st = S.load_state(Path(folder))
            st["settings"]["sync"].update({
                "enabled": True, "transport": "peer", "passphrase": "verify-passphrase-123",
                "categories": {"conversations": True, "memory": True, "preferences": True,
                               "recipes": False, "prompts": False, "projects": False,
                               "knowledge_meta": True, "attachments_meta": False},
            })
            mem = MemoryStore(Path(folder) / "memory.db")
            kn = K.KnowledgeStore(Path(folder) / "knowledge")
            eng = SYNC.SyncEngine(Path(folder), st, mem, kn)
            srv = SYNCP.SyncHTTPServer(folder, port=0, device_id=eng.ensure_device_id())
            if not srv.start():
                raise RuntimeError("Cannot start loopback sync server: " + srv.error)
            states.append(st); mems.append(mem); knows.append(kn); engines.append(eng); servers.append(srv)
        try:
            for i, j in ((0, 1), (1, 0)):
                cfg = engines[i].config()
                cfg["remote_url"] = servers[j].url()
                states[i]["settings"]["sync"] = cfg
                engines[i].save()
            sa, sb = states
            sa["chats"]["verify-chat"] = {
                "title": "Verification conversation",
                "messages": [{"role": "user", "content": "hello"},
                             {"role": "assistant", "content": "hello from A"}],
                "updated": time.time() + 1,
            }
            sa["settings"]["instructions"] = "Verification instruction."
            mems[0].add_fact("Verification memory note.")
            note = Path(a) / "verify-note.md"
            note.write_text("# Verification note\nLoopback encrypted synchronization content.", encoding="utf-8")
            knows[0].ingest_file(note, "General Knowledge")
            engines[0].sync_now()
            r_b = engines[1].sync_now()
            engines[0].sync_now()
            conv_ok = "verify-chat" in sb["chats"] and sb["chats"]["verify-chat"]["messages"][-1]["content"] == "hello from A"
            pref_ok = sb["settings"].get("instructions") == "Verification instruction."
            mem_ok = any(r["content"] == "Verification memory note." for r in mems[1].list_records())
            know_ok = bool(knows[1].retrieve("loopback encrypted synchronization"))
            checks.append(_check("sync_conversations", conv_ok, "peer conversation copied"))
            checks.append(_check("sync_preferences_instructions", pref_ok, "instructions copied"))
            checks.append(_check("sync_memory", mem_ok, "memory record copied"))
            checks.append(_check("sync_knowledge_selected_collections", know_ok, "knowledge content copied and retrievable"))
            # Conflict is preserved, not silently overwritten, and resolves explicitly.
            sa["chats"]["verify-chat"]["messages"][-1]["content"] = "A edit"
            sb["chats"]["verify-chat"]["messages"][-1]["content"] = "B edit"
            engines[0].sync_now()
            rb = engines[1].sync_now()
            conflict_ok = (len(rb.get("conflicts", [])) == 1
                           and sb["chats"]["verify-chat"]["messages"][-1]["content"] == "B edit")
            if conflict_ok:
                engines[1].resolve_conflict(rb["conflicts"][0]["id"], "remote")
                engines[1].sync_now()
                engines[0].sync_now()
                conflict_ok = sb["chats"]["verify-chat"]["messages"][-1]["content"] == "A edit"
            checks.append(_check("sync_conflict_review", conflict_ok, "conflict kept and remote choice applied"))
            # Offline: peer server down -> status offline and pending queue retained.
            servers[1].stop()
            sa["chats"]["verify-chat"]["messages"][-1]["content"] = "A offline edit"
            roff = engines[0].sync_now()
            offline_ok = roff.get("status") == "offline" and engines[0].status()["pending"] >= 1
            checks.append(_check("sync_offline_queue", offline_ok, "offline status and pending item recorded"))
            # Reconnect: restart server, automatic/manual retry recovers.
            if servers[1].start():
                cfg = engines[0].config()
                cfg["remote_url"] = servers[1].url()
                states[0]["settings"]["sync"] = cfg
                rrec = engines[0].sync_now()
                engines[1].sync_now()
                rec_ok = rrec.get("status") == "ok" and sb["chats"]["verify-chat"]["messages"][-1]["content"] == "A offline edit"
            else:
                rec_ok = False
            checks.append(_check("sync_offline_recovery", rec_ok, "queued edit delivered after reconnect"))
            # Deletion propagation.
            del sa["chats"]["verify-chat"]
            engines[0].sync_now()
            engines[1].sync_now()
            del_ok = bool((sb["chats"].get("verify-chat") or {}).get("deleted"))
            checks.append(_check("sync_deletion", del_ok, "deletion marker propagated"))
            # Loopback-only enforcement and wrong passphrase rejection.
            checks.append(_check("sync_loopback_only", not SYNCP.is_loopback_url("http://192.0.2.10:10202"),
                                 "public peer URL refused"))
            try:
                SYNC.open_envelope(SYNC.make_envelope({"format": "adam-oracle-sync-v1", "device": "x",
                                                       "created": 1, "categories": [], "changes": []},
                                                      SYNC.SyncCrypto("verify-passphrase-123"), {}),
                                   SYNC.SyncCrypto("wrong-passphrase-456"))
                wrong_ok = False
            except SYNC.SyncError:
                wrong_ok = True
            checks.append(_check("sync_wrong_passphrase_rejected", wrong_ok, "authentication failure detected"))
            checks.append(_check("sync_health_endpoint", r_b.get("status") in ("ok",), "device " + engines[1].status()["device_id"]))
        finally:
            for srv in servers:
                try:
                    srv.stop()
                except Exception:
                    pass
            for m in mems:
                m.close()
            for k in knows:
                k.close()
    return checks


def _safe_voice_check():
    checks = []
    matcher = WAKE.WakeWordMatcher("Hey Adam", 0.5)
    hit, score, _ratio = matcher.match("hey adam what is the weather today")
    checks.append(_check("voice_wake_matcher", hit, "configured phrase matched in local transcript"))
    wrong, _s, _r = matcher.match("please open the calendar")
    checks.append(_check("voice_wake_false_positive_control", not wrong, "unrelated phrase rejected"))
    pcm = WAKE.pcm_silence(500) + WAKE.pcm_tone(700) + WAKE.pcm_silence(900)
    events = WAKE.VadSegmenter().process_pcm(pcm)
    checks.append(_check("voice_vad_synthetic", events["speech_started"] and events["speech_ended"],
                         f"speech_ms={events['speech_ms']}"))
    spoken = []
    done = {"called": False}
    streamer = WAKE.SpeechStreamer(lambda text, cb: (spoken.append(text), cb()), lambda: done.update(called=True))
    streamer.start("First sentence. **Second** sentence.\n\n```python\nprint('not spoken')\n```\nThird sentence.")
    checks.append(_check("voice_sentence_streaming", done["called"] and len(spoken) == 3 and
                         all("print" not in s for s in spoken), f"sentences={len(spoken)}"))
    return checks


def _safe_other_checks(folder=None):
    checks = []
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "profile"
        src.mkdir()
        (src / "assistant-v2.json").write_text('{"chats": {}}', encoding="utf-8")
        res = BK.backup_data(src, backup_root=Path(td) / "backups", label="verify")
        out = BK.restore_data(res["path"], src, backup_root=Path(td) / "backups")
        checks.append(_check("backup_restore_roundtrip", (src / "assistant-v2.json").exists() and
                             bool(out.get("safety_backup")), "manifest and safety backup"))
    s = S.normalize_settings({})
    engines = {"ADAM": {"online": True, "latency_ms": 5, "ram_mib": 4000, "local": True, "ready": True},
               "ORACLE": {"online": True, "latency_ms": 40, "ram_mib": None, "local": False, "ready": True}}
    simple = R.decide("Auto", "Quick", "What time is my reminder?", s, engines)
    complex_dec = R.decide("Auto", "Deep", "Compare three architecture designs with tradeoffs", s, engines)
    checks.append(_check("auto_routing_simple_voice_to_adam",
                         R.decide("Auto", "Quick", "what is the weather today", s, engines,
                                  interaction="voice")["engine"] == "ADAM", simple["engine"]))
    checks.append(_check("auto_routing_complex_to_oracle", complex_dec["engine"] == "ORACLE", complex_dec["engine"]))
    checks.append(_check("autostart_helper_available", callable(REL.set_autostart), "user-level only"))
    return checks


def run_safe_checks(assistant="ADAM", folder=None, voice_dir=None):
    checks = [_check("version", __version__ == "3.2.1", "version " + __version__)]
    checks += _safe_other_checks(folder)
    try:
        checks += _safe_sync_check()
    except Exception as exc:
        checks.append(_check("sync_peer_suite", False, str(exc)))
    checks += _safe_voice_check()
    deps = REL.dependency_report(voice_dir)
    checks.append(_check("dependencies_core", deps["ok"], "python and tkinter"))
    checks.append(_check("dependencies_optional", deps["optional_ok"],
                         "openssl, arecord, aplay, voice worker/venv",
                         missing=[k for k, v in deps["items"].items() if not v.get("ok")]))
    return {"assistant": assistant, "mode": "safe-local", "version": __version__,
            "ok": all(c["ok"] for c in checks), "checks": checks,
            "note": "No Rapture connection and no model benchmark was run."}


def _tiny_inference(local, target, settings):
    """One short request through the normal engine path. Use only with approval."""
    base = E.endpoint(local, target, settings)
    h = E.health(base, min(5, float(settings.get("connect_timeout", 5))))
    if not h.get("online"):
        return {"ok": False, "error": f"{target} not reachable at {base}"}
    payload = E.build_payload(target, "Quick", "Efficient",
                              [{"role": "user", "content": "Reply with only the word OK."}],
                              settings, context="", score=None, voice=False)
    req = E.Request()
    text, _usage, _finish, _first, _metrics = req.run(base, payload, min(60, int(settings.get("timeout", 60))),
                                                      lambda _t: None)
    return {"ok": bool((text or "").strip()), "engine": target, "base": base, "text": (text or "")[:80]}


def run_inference_checks(assistant="ADAM", folder=None, allow_remote=False):
    folder = Path(folder) if folder else S.default_folder_for(assistant)
    state = S.load_state(folder)
    settings = state["settings"]
    other = "ORACLE" if assistant == "ADAM" else "ADAM"
    checks = []
    local_res = _tiny_inference(assistant, assistant, settings)
    checks.append(_check("local_inference", local_res.get("ok"), local_res.get("error", local_res.get("text", ""))))
    if allow_remote:
        remote_res = _tiny_inference(assistant, other, settings)
        checks.append(_check("remote_inference", remote_res.get("ok"),
                             remote_res.get("error", remote_res.get("text", ""))))
    else:
        checks.append(_check("remote_inference", True, "SKIPPED: requires explicit --allow-remote approval",
                             skipped=True))
    return checks


def full_report(assistant="ADAM", folder=None, voice_dir=None, allow_remote=False, inference=False):
    report = run_safe_checks(assistant, folder, voice_dir)
    if inference:
        try:
            report["checks"] += run_inference_checks(assistant, folder, allow_remote=allow_remote)
        except Exception as exc:
            report["checks"].append(_check("inference_checks", False, str(exc)))
        report["ok"] = all(c["ok"] for c in report["checks"] if not c.get("skipped"))
        report["mode"] = "safe-local+approved-inference" if allow_remote else "safe-local+local-inference"
    report["note"] = ("Remote inference requires --inference --allow-remote on each laptop. "
                      "Run this script on Eden (ADAM) and Rapture (ORACLE) for both directions. "
                      "Remote inference stays unverified until that approved run is recorded.")
    return report
