"""Startup, background and reliability helpers (no privileged changes)."""
import fcntl
import os
import time
from pathlib import Path

from . import settings as S


def autostart_path(assistant, config_home=None):
    base = Path(config_home or os.getenv("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "autostart" / f"{assistant.lower()}-native.desktop"


def set_autostart(assistant, launch_command, enabled, config_home=None):
    """Create or remove a per-user autostart entry. Never uses sudo or system units."""
    path = autostart_path(assistant, config_home)
    if not enabled:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return {"enabled": False, "path": str(path), "changed": True}
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = str(launch_command).strip()
    if not cmd:
        raise ValueError("Launch command is empty.")
    # Quote the executable path; add --minimized when not already present.
    if "--minimized" not in cmd:
        cmd = cmd + " --minimized"
    content = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name={assistant} (start at login)\n"
        "Comment=Optional ADAM/ORACLE startup entry (user-level)\n"
        f"Exec={cmd}\n"
        "Icon=applications-science\n"
        "Terminal=false\n"
        "X-GNOME-Autostart-enabled=true\n"
        "Hidden=false\n"
    )
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return {"enabled": True, "path": str(path), "command": cmd, "changed": True}


def autostart_enabled(assistant, config_home=None):
    return autostart_path(assistant, config_home).exists()


def default_launch_command(assistant, folder=None):
    if folder is None:
        return str(Path.home() / ".local" / "bin" / f"{assistant.lower()}-native")
    return f'python3 "{Path(folder) / "app-v3.py"}" --local {assistant} --folder "{folder}"'


class MicLock:
    """Advisory cross-process microphone lock (ADAM and ORACLE can both open audio)."""

    def __init__(self, name="microphone", runtime_dir=None):
        self.runtime_dir = Path(runtime_dir or os.getenv("XDG_RUNTIME_DIR") or "/tmp")
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.runtime_dir / f"adam-oracle-{name}.lock"
        self.fd = None

    def acquire(self):
        if self.fd is not None:
            return True
        try:
            fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()} {time.time():.3f}\n".encode())
            self.fd = fd
            return True
        except (BlockingIOError, OSError):
            try:
                os.close(fd)  # type: ignore[has-type]
            except Exception:
                pass
            return False

    def release(self):
        fd, self.fd = self.fd, None
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
            except OSError:
                pass

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *_exc):
        self.release()
        return False


def recover_interrupted(state, now=None):
    """Repair state left by a crash or forced exit during an answer.

    Streaming markers are cleared, partial answers stay visible and are
    marked interrupted so the user can regenerate them. Returns the number of
    repaired messages."""
    changed = 0
    now = float(now or time.time())
    if not isinstance(state, dict):
        return 0
    for chat in (state.get("chats") or {}).values():
        if not isinstance(chat, dict):
            continue
        for msg in chat.get("messages") or []:
            if not isinstance(msg, dict):
                continue
            if msg.get("streaming"):
                msg["streaming"] = False
                msg["partial"] = True
                msg["interrupted"] = True
                changed += 1
            if msg.get("pending"):
                msg["pending"] = False
                msg["partial"] = True
                msg["interrupted"] = True
                changed += 1
    for key in ("active_request", "_pending_request"):
        if state.pop(key, None) is not None:
            changed += 1
    return changed


def mark_interrupted_message(state, chat_id=None):
    """Mark the last assistant message of a chat as interrupted."""
    if not isinstance(state, dict):
        return False
    cid = chat_id if chat_id is not None else state.get("current")
    chat = (state.get("chats") or {}).get(cid)
    if not isinstance(chat, dict):
        return False
    for msg in reversed(chat.get("messages") or []):
        if isinstance(msg, dict) and msg.get("role") == "assistant" and msg.get("partial"):
            msg["interrupted"] = True
            msg.pop("streaming", None)
            return True
    return False


def backup_due(last_run, interval_hours, now=None):
    try:
        interval = float(interval_hours)
        last = float(last_run or 0)
    except (TypeError, ValueError):
        return True
    if interval <= 0:
        return False
    return (float(now or time.time()) - last) >= interval * 3600


def first_run_marker(folder):
    return Path(folder) / ".first-run-setup"


def should_show_first_run(folder):
    return first_run_marker(folder).exists()


def clear_first_run(folder):
    try:
        first_run_marker(folder).unlink(missing_ok=True)
    except OSError:
        pass


def dependency_report(voice_dir=None):
    """Non-invasive dependency check used by installer and diagnostics."""
    import shutil
    py_ok = True
    tk_ok = True
    try:
        import tkinter  # noqa: F401
    except Exception:
        tk_ok = False
    items = {
        "python": {"ok": py_ok, "path": shutil.which("python3") or ""},
        "tkinter": {"ok": tk_ok},
        "openssl": {"ok": bool(shutil.which("openssl"))},
        "arecord": {"ok": bool(shutil.which("arecord"))},
        "aplay": {"ok": bool(shutil.which("aplay"))},
    }
    if voice_dir:
        vd = Path(voice_dir)
        items["voice_worker"] = {"ok": (vd / "worker.py").exists()}
        items["voice_venv"] = {"ok": (vd / "venv/bin/python").exists()}
    return {"ok": all(v.get("ok") for k, v in items.items() if k in ("python", "tkinter")),
            "optional_ok": all(v.get("ok") for v in items.values()), "items": items}
