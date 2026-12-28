"""Local backups of user data and source (no models, credentials or venvs)."""
import json
import shutil
import time
from pathlib import Path

FILES = ("assistant-v2.json", "memory.db", "knowledge/knowledge.db", "knowledge/originals",
         "benchmarks.json", "research.json", "voice/settings.json", "imports/batches.json")
AUTO_PREFIX = "auto-"


def timestamp(now=None):
    return time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) if now else time.strftime("%Y%m%d-%H%M%S")


def backup_data(folder, backup_root=None, files=FILES, label="data", now=None):
    folder = Path(folder)
    root = Path(backup_root).expanduser() if backup_root else Path.home() / "AI-Backups"
    stamp = timestamp(now)
    dest = root / f"{label}-{stamp}"
    n = 1
    while dest.exists():
        dest = root / f"{label}-{stamp}-{n}"
        n += 1
    dest.mkdir(parents=True, exist_ok=True)
    try:
        import os
        os.chmod(dest, 0o700)
    except OSError:
        pass
    copied = []
    for rel in files:
        src = folder / rel
        target = dest / rel
        if src.exists() and src.is_dir():
            # Copy a directory tree (for example knowledge originals).
            shutil.copytree(src, target, dirs_exist_ok=True)
            copied.append(rel)
        elif src.exists() and src.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
            copied.append(rel)
    manifest_label = f"{AUTO_PREFIX}{stamp}" if label == AUTO_PREFIX[:-1] else label
    manifest = {"created": float(now or time.time()), "source": str(folder), "files": copied,
                "label": manifest_label, "version": 2}
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return {"path": str(dest), "files": copied, "manifest": manifest}


def restore_data(backup_dir, folder, backup_root=None):
    """Restore files from a backup folder. Makes a safety backup first."""
    backup_dir = Path(backup_dir)
    folder = Path(folder)
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.exists():
        raise ValueError("Not an ADAM/ORACLE backup (manifest.json missing).")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    safety = backup_data(folder, backup_root=backup_root, label="pre-restore")
    restored = []
    for rel in manifest.get("files", []):
        src = backup_dir / rel
        if not src.exists():
            continue
        target = folder / rel
        if src.is_dir():
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(src, target)
            restored.append(rel)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
            restored.append(rel)
    return {"restored": restored, "safety_backup": safety["path"]}


def list_backups(backup_root=None):
    root = Path(backup_root).expanduser() if backup_root else Path.home() / "AI-Backups"
    if not root.exists():
        return []
    out = []
    for d in sorted(root.iterdir(), reverse=True):
        if d.is_dir() and (d / "manifest.json").exists():
            try:
                m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
                out.append({"path": str(d), "created": m.get("created"), "files": m.get("files", []),
                            "label": m.get("label", "")})
            except Exception:
                continue
    return out


def prune_backups(backup_root=None, retain=10):
    """Keep the newest N automatic backups; manual backups are never removed."""
    try:
        keep = max(1, int(retain))
    except (TypeError, ValueError):
        keep = 10
    root = Path(backup_root).expanduser() if backup_root else Path.home() / "AI-Backups"
    removed = []
    autos = []
    if root.exists():
        for d in root.iterdir():
            if not d.is_dir():
                continue
            try:
                m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
            except Exception:
                continue
            if str(m.get("label", "")).startswith(AUTO_PREFIX):
                autos.append((float(m.get("created") or 0), d))
    autos.sort(reverse=True)
    for _created, d in autos[keep:]:
        shutil.rmtree(d, ignore_errors=True)
        removed.append(str(d))
    return removed


def latest_auto_backup(backup_root=None):
    root = Path(backup_root).expanduser() if backup_root else Path.home() / "AI-Backups"
    if not root.exists():
        return None
    best = None
    for d in root.iterdir():
        try:
            m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
        except Exception:
            continue
        if str(m.get("label", "")).startswith(AUTO_PREFIX):
            created = float(m.get("created") or 0)
            if best is None or created > best[0]:
                best = (created, str(d), m)
    return {"path": best[1], "created": best[0], "manifest": best[2]} if best else None


def auto_backup(folder, backup_root=None, retain=10, interval_hours=24, files=FILES, now=None):
    """Create an automatic backup when due, then prune old automatic backups."""
    now = float(now or time.time())
    last = latest_auto_backup(backup_root)
    if last and interval_hours and interval_hours > 0:
        if now - last["created"] < float(interval_hours) * 3600:
            return {"created": False, "reason": "not_due", "latest": last["path"]}
    res = backup_data(folder, backup_root=backup_root, files=files,
                      label=AUTO_PREFIX[:-1], now=now)
    removed = prune_backups(backup_root, retain)
    return {"created": True, "path": res["path"], "files": res["files"], "removed_old": removed,
            "manifest": res["manifest"]}


def verify_backup(backup_dir):
    """Check that a backup folder has a readable manifest and files."""
    backup_dir = Path(backup_dir)
    mp = backup_dir / "manifest.json"
    if not mp.exists():
        return {"ok": False, "error": "manifest.json missing"}
    try:
        m = json.loads(mp.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    files = [f for f in m.get("files", []) if (backup_dir / f).exists()]
    return {"ok": bool(files), "files": files, "created": m.get("created"), "label": m.get("label", "")}
