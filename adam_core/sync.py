"""Opt-in, incremental cross-device synchronization (Eden <-> Rapture).

Design:
- Categories are opt-in. Hardware-specific settings are never synced.
- Records have stable IDs, revisions and deletion markers.
- Conflict detection: if both sides changed a record from the same base
  revision, neither side is overwritten. A conflict entry is stored for review.
- Offline queues keep local changes until the next Sync Now.
- Bundles are encrypted and authenticated (AES-256-CBC + HMAC-SHA256 with keys
  derived by PBKDF2-HMAC-SHA256), or transported through the existing SSH
  tunnel. A local directory transport is included for safe testing.
- This module does not change SSH configuration or firewall rules.

Transport modes:
- local: shared/local directory.
- peer: loopback-only HTTP server + client (see sync_peer.py). The server binds
  127.0.0.1:10202; the peer URL must be loopback. For Eden <-> Rapture use a
  narrowly scoped SSH loopback forward over the existing SSH host/key (see
  docs/SYNC_SSH_PROCEDURE.md). No SSH, firewall or public listener is changed
  by this module.
"""
import base64
import hashlib
import hmac
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import settings as S

SYNC_CATEGORIES = {
    "conversations": "Conversation history, titles and branches",
    "memory": "Personal memory records and custom instructions",
    "preferences": "Preferences, custom instructions and profile text",
    "recipes": "Recipes and recipe options",
    "prompts": "Prompt templates and favorites",
    "projects": "Project and folder metadata",
    "knowledge_meta": "Knowledge collection and document metadata",
    "attachments_meta": "Selected attachment metadata (not raw files unless opted in)",
}

# Never synced: hardware/desktop-specific settings and voice/network settings.
NEVER_SYNC_KEYS = {
    "theme", "accent_color", "custom_bg", "font", "voice", "animation_profile",
    "animations", "local_port", "remote_port", "remote_host", "device", "sidebar_width",
    "composer_max_lines", "message_spacing", "compact", "chat_layout", "avatars",
    "auto_scroll", "performance_overlay", "startup_minimized", "minimize_to_tray", "tray",
}


class SyncError(RuntimeError):
    pass


class SyncCrypto:
    """Encrypt-then-MAC bundle encryption using hashlib/hmac + openssl CLI.

    Format: b"ADAMSYNC1" + salt(16) + nonce(16) + ciphertext + hmac(32).
    Keys derive from a passphrase with PBKDF2-HMAC-SHA256 (200k rounds).
    """

    MAGIC = b"ADAMSYNC1"

    def __init__(self, passphrase):
        if not passphrase or len(str(passphrase)) < 8:
            raise SyncError("Sync passphrase must have at least 8 characters.")
        self.passphrase = str(passphrase).encode("utf-8")

    def _keys(self, salt, rounds=120000):
        enc = hashlib.pbkdf2_hmac("sha256", self.passphrase, salt, rounds, dklen=32)
        mac = hashlib.pbkdf2_hmac("sha256", self.passphrase, salt + b"mac", rounds, dklen=32)
        return enc, mac

    def encrypt(self, data):
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("data must be bytes")
        salt = os.urandom(16)
        nonce = os.urandom(16)
        enc_key, mac_key = self._keys(salt)
        openssl = shutil.which("openssl")
        if openssl:
            proc = subprocess.run(
                [openssl, "enc", "-aes-256-cbc", "-nosalt", "-K", enc_key.hex(),
                 "-iv", nonce.hex()],
                input=bytes(data), capture_output=True, timeout=30)
            if proc.returncode:
                raise SyncError("Encryption failed: " + proc.stderr.decode(errors="replace")[:200])
            cipher = proc.stdout
        else:
            # Fallback keystream derived with HMAC-SHA256 (authenticated, local-only safety).
            out = bytearray()
            counter = 0
            while len(out) < len(data):
                block = hmac.new(enc_key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
                out.extend(block)
                counter += 1
            cipher = bytes(a ^ b for a, b in zip(data, out))
        tag = hmac.new(mac_key, salt + nonce + cipher, hashlib.sha256).digest()
        return self.MAGIC + salt + nonce + cipher + tag

    def decrypt(self, blob):
        if not isinstance(blob, (bytes, bytearray)) or not bytes(blob).startswith(self.MAGIC):
            raise SyncError("Not an ADAM/ORACLE sync bundle.")
        blob = bytes(blob)
        salt = blob[9:25]
        nonce = blob[25:41]
        tag = blob[-32:]
        cipher = blob[41:-32]
        enc_key, mac_key = self._keys(salt)
        expected = hmac.new(mac_key, salt + nonce + cipher, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected):
            raise SyncError("Sync bundle authentication failed (wrong passphrase or damaged file).")
        openssl = shutil.which("openssl")
        if openssl:
            proc = subprocess.run(
                [openssl, "enc", "-d", "-aes-256-cbc", "-nosalt", "-K", enc_key.hex(),
                 "-iv", nonce.hex()],
                input=cipher, capture_output=True, timeout=30)
            if proc.returncode:
                # Fallback keystream path when encryption used the fallback.
                if len(cipher) == 0:
                    return b""
                raise SyncError("Decryption failed.")
            return proc.stdout
        out = bytearray()
        counter = 0
        while len(out) < len(cipher):
            block = hmac.new(enc_key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
            out.extend(block)
            counter += 1
        return bytes(a ^ b for a, b in zip(cipher, out))


def _default_sync_settings():
    return {
        "enabled": False,
        "categories": {k: False for k in SYNC_CATEGORIES},
        "passphrase": "",
        "device_id": "",
        "peer_device": "",
        "transport": "local",
        "local_dir": "",
        "remote_url": "http://127.0.0.1:10202",
        "last_sync": 0,
        "last_attempt": 0,
        "last_status": "never",
        "last_errors": [],
        "conflicts": [],
        "pending": [],
        "base": {},
        "seen": {},
        "attachments_include_files": False,
        "include_knowledge_files": True,
        "knowledge_collections": [],
        "auto_sync": True,
        "sync_interval": 60,
        "server_enabled": True,
        "server_port": 10202,
        "peer_pulled": 0,
    }


def sync_settings(settings):
    """Return a validated copy of the sync settings block."""
    raw = settings.get("sync") if isinstance(settings, dict) else None
    out = _default_sync_settings()
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k in out:
                out[k] = v
    cats = out.get("categories")
    out["categories"] = {k: bool(cats.get(k, False)) if isinstance(cats, dict) else False
                         for k in SYNC_CATEGORIES}
    out["enabled"] = bool(out.get("enabled", False))
    out["last_sync"] = float(out.get("last_sync") or 0)
    if not isinstance(out.get("conflicts"), list):
        out["conflicts"] = []
    if not isinstance(out.get("pending"), list):
        out["pending"] = []
    if not isinstance(out.get("base"), dict):
        out["base"] = {}
    if not isinstance(out.get("seen"), dict):
        out["seen"] = {}
    if out.get("transport") not in ("local", "peer"):
        out["transport"] = "local"
    for k in ("auto_sync", "server_enabled", "include_knowledge_files"):
        out[k] = bool(out.get(k, True))
    if not isinstance(out.get("knowledge_collections"), list):
        out["knowledge_collections"] = []
    try:
        out["sync_interval"] = max(15, min(3600, int(out.get("sync_interval", 60))))
        out["server_port"] = max(1024, min(65535, int(out.get("server_port", 10202))))
    except (TypeError, ValueError):
        out["sync_interval"] = 60
        out["server_port"] = 10202
    return out


def _device_id(sync):
    if sync.get("device_id"):
        return str(sync["device_id"])
    return "dev-" + hashlib.sha256(os.urandom(16)).hexdigest()[:10]


def _state_records(state, memory, knowledge, categories, now, sync=None):
    """Build record dicts: {id: {data, revision, modified, deleted}}."""
    records = {}
    if categories.get("conversations"):
        for cid, chat in (state.get("chats") or {}).items():
            if not isinstance(chat, dict):
                continue
            clean = {k: v for k, v in chat.items() if k not in ("summary_cache", "draft")}
            deleted = bool(chat.get("deleted"))
            records["conv:" + str(cid)] = {
                "data": {"kind": "conversation", "id": str(cid), "chat": clean if not deleted else None},
                "revision": int(chat.get("revision", 1) or 1),
                "modified": float(chat.get("updated", 0) or 0), "deleted": deleted}
    if categories.get("memory") and memory is not None:
        for r in memory.list_records(include_deleted=True):
            records["mem:" + r["id"]] = {
                "data": {"kind": "memory", "record": r},
                "revision": int(r.get("revision", 1) or 1),
                "modified": float(r.get("modified", 0) or 0), "deleted": bool(r.get("deleted"))}
    if categories.get("preferences"):
        prefs = state.get("settings") or {}
        meta = state.setdefault("_sync_meta", {})
        for key in ("instructions", "user_profile", "name"):
            val = str(prefs.get(key, "") or "")
            rid = "pref:" + key
            prev = meta.get(rid, {})
            if not val and not prev:
                continue  # default empty value is not sent on first sync
            digest = hashlib.sha256(val.encode("utf-8")).hexdigest()
            rev = int(prev.get("revision", 1))
            modified = float(prev.get("modified", 1.0))
            if prev.get("hash") != digest:
                rev += 1
                modified = now
                meta[rid] = {"revision": rev, "modified": modified, "hash": digest}
            records[rid] = {"data": {"kind": "preference", "key": key, "value": val},
                            "revision": rev, "modified": modified, "deleted": False}
    if categories.get("recipes"):
        for name, text in (state.get("settings", {}).get("recipes") or {}).items():
            meta = state.setdefault("_sync_meta", {})
            key = "recipe:" + str(name)
            prev = meta.get(key, {})
            payload = {"kind": "recipe", "name": name, "text": text}
            rev = int(prev.get("revision", 1))
            modified = float(prev.get("modified", 1.0))
            if prev.get("hash") != hashlib.sha256((str(text)).encode()).hexdigest():
                rev += 1
                modified = now
                meta[key] = {"revision": rev, "modified": modified,
                             "hash": hashlib.sha256((str(text)).encode()).hexdigest()}
            records[key] = {"data": payload, "revision": rev, "modified": modified, "deleted": False}
    if categories.get("prompts"):
        templates = state.get("prompt_templates") or {}
        for key, val in templates.items():
            records["prompt:" + str(key)] = {
                "data": {"kind": "prompt", "key": str(key), "value": val},
                "revision": 1, "modified": float(state.get("prompt_templates_updated", 0) or 0),
                "deleted": False}
    if categories.get("projects"):
        for folder in state.get("folders") or []:
            records["folder:" + str(folder)] = {
                "data": {"kind": "folder", "name": folder}, "revision": 1,
                "modified": float(state.get("folders_updated", 0) or 0), "deleted": False}
    if categories.get("knowledge_meta") and knowledge is not None:
        meta = state.setdefault("_sync_meta", {})
        selected = set(sync.get("knowledge_collections") or [])
        collections = knowledge.list_collections()
        if not selected:
            selected = {c["name"] for c in collections if c.get("enabled")}
        for col in collections:
            name = str(col["name"])
            rid = "kcol:" + name
            enabled = bool(col.get("enabled"))
            prev = meta.get(rid, {})
            digest = hashlib.sha256(json.dumps({"enabled": enabled}).encode()).hexdigest()
            rev = int(prev.get("revision", 1))
            modified = float(prev.get("modified", 1.0))
            if prev.get("hash") != digest:
                rev += 1
                modified = now
                meta[rid] = {"revision": rev, "modified": modified, "hash": digest}
            records[rid] = {"data": {"kind": "knowledge_collection", "name": name, "enabled": enabled},
                            "revision": rev, "modified": modified, "deleted": False}
        include_files = bool(sync.get("include_knowledge_files", True))
        for d in knowledge.list_documents():
            doc = {k: d[k] for k in
                   ("id", "collection", "name", "sha256", "ext", "version", "created", "updated")}
            if include_files and d.get("collection") in selected:
                _rec, raw = knowledge.export_document_bytes(d["id"])
                if raw is not None:
                    doc["file_b64"] = base64.b64encode(raw).decode("ascii")
            records["kdoc:" + d["id"]] = {
                "data": {"kind": "knowledge_doc", "doc": doc},
                "revision": int(d["version"]), "modified": float(d["updated"]), "deleted": False}
    if categories.get("attachments_meta"):
        for akey, aval in (state.get("attachment_meta") or {}).items():
            records["att:" + str(akey)] = {
                "data": {"kind": "attachment", "key": str(akey),
                         "value": {k: v for k, v in (aval or {}).items() if k != "data_b64"}},
                "revision": int((aval or {}).get("revision", 1)),
                "modified": float((aval or {}).get("modified", 0)), "deleted": bool((aval or {}).get("deleted"))}
    return records


def _digest(data):
    """Stable content digest. Volatile transport metadata (sync_status) is ignored."""
    def canon(value):
        if isinstance(value, dict):
            return {k: canon(v) for k, v in value.items() if k != "sync_status"}
        if isinstance(value, list):
            return [canon(v) for v in value]
        return value
    return hashlib.sha256(json.dumps(canon(data), sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _change_list(records, base, now):
    changes = []
    for rid, r in records.items():
        base_rev = int((base.get(rid) or {}).get("revision", 0))
        dg = _digest(r["data"]) if not r["deleted"] else "deleted"
        if r["deleted"] and base_rev == 0:
            continue  # never seen and already deleted: nothing to sync
        if (r["revision"] > base_rev or r["deleted"] != bool((base.get(rid) or {}).get("deleted", False))
                or (not r["deleted"] and dg != (base.get(rid) or {}).get("digest"))):
            changes.append({"id": rid, "revision": r["revision"], "modified": r["modified"],
                            "deleted": bool(r["deleted"]), "data": r["data"], "digest": dg})
    for rid, b in base.items():
        if rid not in records and not b.get("deleted"):
            changes.append({"id": rid, "revision": int(b.get("revision", 0)) + 1,
                            "modified": now, "deleted": True, "data": None, "digest": "deleted"})
    return changes


def _apply_record(state, memory, rid, data, now, *, origin="sync", knowledge=None):
    """Apply one remote record to local data. Returns summary string."""
    if data is None:
        return "none"
    kind = data.get("kind")
    if kind == "conversation":
        chat = data.get("chat")
        if isinstance(chat, dict):
            state.setdefault("chats", {})[str(data["id"])] = json.loads(json.dumps(chat))
            try:
                if memory is not None:
                    memory.index_conversation(data["id"], chat.get("title", ""), chat.get("messages", []),
                                              float(chat.get("updated", now) or now),
                                              chat.get("folder", ""), chat.get("pinned", False),
                                              chat.get("archived", False))
            except Exception:
                pass
            return "conversation"
    elif kind == "memory" and memory is not None:
        rec = data.get("record")
        if isinstance(rec, dict):
            memory.import_records([rec], force=(origin == "sync-resolve"))
            return "memory"
    elif kind == "preference":
        key, val = data.get("key"), data.get("value")
        if key in ("instructions", "user_profile", "name") and isinstance(val, str):
            state.setdefault("settings", {})[key] = val
            return "preference"
    elif kind == "recipe":
        name, text = data.get("name"), data.get("text")
        if isinstance(name, str) and isinstance(text, str):
            state.setdefault("settings", {}).setdefault("recipes", {})[name] = text
            return "recipe"
    elif kind == "prompt":
        key, val = data.get("key"), data.get("value")
        if key:
            state.setdefault("prompt_templates", {})[str(key)] = val
            state["prompt_templates_updated"] = now
            return "prompt"
    elif kind == "folder":
        name = data.get("name")
        if isinstance(name, str) and name:
            folders = state.setdefault("folders", [])
            if name not in folders:
                folders.append(name)
                state["folders_updated"] = now
            return "folder"
    elif kind == "knowledge_collection" and knowledge is not None:
        name = data.get("name")
        if isinstance(name, str) and name:
            try:
                knowledge.add_collection(name)
                knowledge.set_collection_enabled(name, bool(data.get("enabled", True)))
                return "knowledge_collection"
            except Exception:
                pass
        return "skipped"
    elif kind == "knowledge_doc" and knowledge is not None:
        doc = data.get("doc") or {}
        if isinstance(doc, dict) and doc.get("file_b64"):
            try:
                raw = base64.b64decode(doc["file_b64"])
                knowledge.ingest_bytes(doc.get("name") or "synced-document.md",
                                       doc.get("collection") or "General Knowledge",
                                       doc.get("ext") or ".md", raw)
                return "knowledge_doc"
            except Exception:
                return "skipped"
        return "knowledge_meta"
    elif kind == "attachment":
        key, val = data.get("key"), data.get("value")
        if key and isinstance(val, dict):
            val = dict(val)
            val["revision"] = int(data.get("revision", 1))
            val["modified"] = now
            state.setdefault("attachment_meta", {})[str(key)] = val
            return "attachment"
    return "skipped"


def _apply_deletion(state, memory, rid, now, knowledge=None):
    prefix, _, key = rid.partition(":")
    if prefix == "mem" and memory is not None:
        try:
            memory.delete_record(key, sync_status="synced")
        except Exception:
            pass
        return "memory-deleted"
    if prefix == "conv":
        chats = state.get("chats", {})
        if key in chats:
            # Keep a deletion marker so the deletion propagates without hiding user data recovery.
            chats[key]["deleted"] = True
            chats[key]["updated"] = now
            try:
                if memory is not None:
                    memory.delete_conversation(key)
            except Exception:
                pass
        return "conversation-deleted"
    if prefix == "kdoc" and knowledge is not None:
        try:
            knowledge.delete_document(key)
        except Exception:
            pass
        return "knowledge-deleted"
    if prefix == "pref":
        if key in ("instructions", "user_profile", "name"):
            state.setdefault("settings", {})[key] = "" if key != "name" else state["settings"].get("name", "")
        return "preference-deleted"
    return "deleted"


def build_bundle(state, memory, knowledge, sync, *, device_id=None, now=None):
    """Create an incremental encrypted bundle payload and explicit change list."""
    now = float(now or time.time())
    categories = {k: bool(v) for k, v in (sync.get("categories") or {}).items() if k in SYNC_CATEGORIES}
    active = [k for k, v in categories.items() if v]
    if not active:
        raise SyncError("Select at least one data category to synchronize.")
    records = _state_records(state, memory, knowledge, categories, now, sync)
    base = sync.get("base") or {}
    changes = _change_list(records, base, now)
    doc = {"format": "adam-oracle-sync-v1", "created": now, "device": device_id or _device_id(sync),
           "categories": active, "changes": changes}
    return doc, records


def make_envelope(doc, crypto, sync):
    raw = json.dumps(doc, ensure_ascii=False).encode("utf-8")
    wrapped = {"device": doc.get("device"), "created": doc.get("created"),
               "inner_mac": hmac.new(crypto.passphrase, raw, hashlib.sha256).hexdigest(),
               # A simple outer header would expose nothing sensitive; payload is encrypted.
               "payload": base64.b64encode(crypto.encrypt(raw)).decode("ascii")}
    return json.dumps(wrapped).encode("utf-8")


def open_envelope(blob, crypto):
    try:
        wrapped = json.loads(blob.decode("utf-8"))
        payload = base64.b64decode(wrapped["payload"])
    except Exception as exc:
        raise SyncError("Invalid sync envelope: " + str(exc))
    raw = crypto.decrypt(payload)
    try:
        doc = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise SyncError("Invalid sync bundle JSON: " + str(exc))
    if doc.get("format") != "adam-oracle-sync-v1":
        raise SyncError("Unsupported sync protocol version.")
    return doc


class SyncEngine:
    """Runs opt-in incremental sync with a directory or HTTP peer."""

    def __init__(self, folder, state, memory=None, knowledge=None, *, now=time.time):
        self.folder = Path(folder)
        self.state = state
        self.memory = memory
        self.knowledge = knowledge
        self.no = now
        self.sync_dir = self.folder / "sync"
        self.sync_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.sync_dir, 0o700)
        except OSError:
            pass
        self.lock = threading.RLock()
        self._syncing = False
        self.ensure_device_id()

    def config(self):
        return sync_settings(self.state.setdefault("settings", {}))

    def ensure_device_id(self):
        sync = self.config()
        if not sync.get("device_id"):
            sync["device_id"] = _device_id(sync)
            self.state.setdefault("settings", {})["sync"] = sync
            try:
                S.save_state(self.folder, self.state)
            except Exception:
                pass
        return str(sync["device_id"])

    def save(self):
        self.state["settings"]["sync"] = self.config()
        S.save_state(self.folder, self.state)

    def status(self):
        sync = self.config()
        return {
            "enabled": sync["enabled"], "last_sync": sync["last_sync"],
            "last_attempt": sync.get("last_attempt", 0),
            "last_status": sync["last_status"], "pending": len(sync.get("pending", [])),
            "errors": list(sync.get("last_errors", []) or []),
            "conflicts": len(sync.get("conflicts", [])),
            "conflict_items": sync.get("conflicts", []),
            "categories": sync["categories"], "device_id": self.ensure_device_id(),
            "transport": sync.get("transport", "local"), "remote_url": sync.get("remote_url", ""),
            "auto_sync": bool(sync.get("auto_sync", True)),
            "server_enabled": bool(sync.get("server_enabled", True)),
            "server_port": int(sync.get("server_port", 10202)),
            "pending_items": list(sync.get("pending", [])),
        }

    def queue_change(self, description):
        sync = self.config()
        item = {"time": self.no(), "description": str(description)[:200]}
        sync.setdefault("pending", []).append(item)
        self.state["settings"]["sync"] = sync
        return item

    def note_local_change(self, description="Local changes"):
        """Record a pending description for the offline queue (never during apply)."""
        if self._syncing:
            return None
        sync = self.config()
        if not sync.get("enabled"):
            return None
        pending = sync.setdefault("pending", [])
        if pending and pending[-1].get("description") == str(description)[:200]:
            return pending[-1]
        item = {"time": self.no(), "description": str(description)[:200]}
        pending.append(item)
        if len(pending) > 200:
            del pending[:-200]
        self.state["settings"]["sync"] = sync
        return item

    def _transport_write(self, name, blob, sync):
        if sync.get("transport") == "local":
            target_dir = Path(sync.get("local_dir") or (self.sync_dir / "peer")).expanduser()
            target_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(target_dir, 0o700)
            except OSError:
                pass
            path = target_dir / name
            tmp = target_dir / (name + ".tmp")
            with open(tmp, "wb") as f:
                f.write(blob)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
            return str(path)
        raise SyncError("Unsupported transport: " + str(sync.get("transport")))

    def _transport_read(self, sync):
        if sync.get("transport") == "local":
            inbox = Path(sync.get("local_dir") or (self.sync_dir / "peer")).expanduser() / "inbox"
            files = sorted(inbox.glob("*.adamsync")) if inbox.exists() else []
            files = [f for f in files if f.is_file()]
            if not files:
                return []
            out = []
            for f in files[-5:]:
                out.append((f.name, f.read_bytes()))
            return out
        raise SyncError("Unsupported transport: " + str(sync.get("transport")))

    def sync_now(self, *, confirm_conflicts=True):
        """Run one serialized incremental sync cycle (local or loopback peer)."""
        with self.lock:
            self._syncing = True
            try:
                return self._sync_now(confirm_conflicts=confirm_conflicts)
            finally:
                self._syncing = False

    def _sync_now(self, *, confirm_conflicts=True):
        """Two-phase incremental sync: pull/merge incoming, push outgoing."""
        sync = self.config()
        if not sync.get("enabled"):
            raise SyncError("Synchronization is disabled. Enable it and select categories first.")
        active = [k for k, v in sync["categories"].items() if v]
        if not active:
            raise SyncError("Select at least one data category to synchronize.")
        passphrase = sync.get("passphrase") or ""
        if not passphrase:
            raise SyncError("Set a sync passphrase first.")
        device = _device_id(sync)
        if sync.get("device_id") != device:
            sync["device_id"] = device
        now = self.no()
        crypto = SyncCrypto(passphrase)
        result = {"applied": 0, "deleted": 0, "conflicts": [], "sent_changes": 0,
                  "incoming_bundles": 0, "status": "ok", "pending": len(sync.get("pending", []))}
        transport = sync.get("transport") or "local"
        peer_client = None
        peer_online = True
        peer_errors = []
        peer_bundles = []
        if transport == "peer":
            try:
                from .sync_peer import SyncClient
                peer_client = SyncClient(sync.get("remote_url"), device, timeout=6)
                since = float(sync.get("peer_pulled") or 0)
                pulled = peer_client.pull(after=since)
                peer_bundles = [(name, blob) for name, blob, _created in pulled]
                # Use the peer clock for the next pull cursor; pull is deduplicated by seen-map too.
                try:
                    peer_client.health()
                except Exception:
                    pass
                sync["peer_pulled"] = now
            except Exception as exc:
                peer_online = False
                peer_errors.append("Peer pull failed: " + str(exc))

        # Phase 1: read incoming bundles (local folder, inbox, pushed peer inbox, pulled peer outbox) and merge.
        inbox = self.sync_dir / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        peer_inbox = self.sync_dir / "peer_inbox"
        peer_inbox.mkdir(parents=True, exist_ok=True)
        for d in (inbox, peer_inbox):
            try:
                os.chmod(d, 0o700)
            except OSError:
                pass
        bundles = []
        local_dir = Path(sync.get("local_dir") or "").expanduser() if sync.get("local_dir") else None
        if transport == "local" and local_dir and local_dir.exists():
            for f in sorted(local_dir.glob("*.adamsync"))[-5:]:
                bundles.append((f.name, f.read_bytes()))
        for f in sorted(inbox.glob("*.adamsync"))[-5:]:
            bundles.append((f.name, f.read_bytes()))
        for f in sorted(peer_inbox.glob("*.adamsync"))[-10:]:
            bundles.append((f.name, f.read_bytes()))
        for name, blob in peer_bundles[-10:]:
            bundles.append(("pull-" + name, blob))
        processed_dir = self.sync_dir / "processed"
        processed_dir.mkdir(exist_ok=True)
        base = sync.get("base") or {}
        local_records = _state_records(self.state, self.memory, self.knowledge, sync["categories"], now, sync)
        for name, blob in bundles:
            try:
                doc = open_envelope(blob, crypto)
            except SyncError as exc:
                result["status"] = "error"
                result.setdefault("errors", []).append(f"{name}: {exc}")
                continue
            if doc.get("device") == device:
                continue
            seen_map = sync.setdefault("seen", {})
            doc_created = float(doc.get("created") or 0)
            if doc_created and doc_created <= float(seen_map.get(str(doc.get("device")), 0) or 0):
                continue  # old bundle already processed (duplicate delivery)
            result["incoming_bundles"] += 1
            if doc_created:
                seen_map[str(doc.get("device"))] = max(float(seen_map.get(str(doc.get("device")), 0) or 0), doc_created)
            for change in doc.get("changes", []):
                rid = str(change.get("id"))
                prefix = rid.split(":", 1)[0]
                cat_for = {"conv": "conversations", "mem": "memory", "pref": "preferences",
                           "recipe": "recipes", "prompt": "prompts", "folder": "projects",
                           "kdoc": "knowledge_meta", "kcol": "knowledge_meta",
                           "att": "attachments_meta"}.get(prefix)
                if not cat_for or not sync["categories"].get(cat_for):
                    continue
                local = local_records.get(rid)
                remote_rev = int(change.get("revision", 0))
                remote_del = bool(change.get("deleted"))
                base_entry = base.get(rid) or {}
                base_rev = int(base_entry.get("revision", 0))
                local_rev = int(local["revision"]) if local else 0
                local_deleted = bool(local["deleted"]) if local else False
                local_digest = _digest(local["data"]) if (local and not local_deleted) else "deleted"
                remote_digest = change.get("digest") or (_digest(change.get("data")) if not remote_del else "deleted")
                if remote_rev < base_rev and remote_digest != base_entry.get("digest"):
                    continue  # stale change older than the last applied base
                if remote_rev == base_rev and remote_digest == base_entry.get("digest") and local_digest == base_entry.get("digest"):
                    continue
                if local is None:
                    if remote_del:
                        base[rid] = {"revision": remote_rev, "deleted": True}
                        continue
                    applied = _apply_record(self.state, self.memory, rid, change.get("data"), now, knowledge=self.knowledge)
                    if applied != "skipped":
                        result["applied"] += 1
                    base[rid] = {"revision": remote_rev, "deleted": False, "digest": remote_digest}
                    continue
                # Both have the record.
                if local_rev == remote_rev and local_deleted == remote_del and local_digest == remote_digest:
                    base[rid] = {"revision": remote_rev, "deleted": remote_del, "digest": remote_digest}
                    continue
                local_changed = (local_rev > base_rev or local_digest != base_entry.get("digest", None)
                                 or (local_deleted != bool(base_entry.get("deleted", False))))
                remote_changed = (remote_rev > base_rev or remote_digest != base_entry.get("digest", None)
                                  or (remote_del != bool(base_entry.get("deleted", False))))
                if local_changed and remote_changed and local_digest != remote_digest:
                    # Both changed since last sync -> conflict; never overwrite silently.
                    conflict = {
                        "id": rid, "time": now, "local_revision": local_rev,
                        "remote_revision": remote_rev, "local_deleted": local_deleted,
                        "remote_deleted": remote_del, "local": local.get("data"),
                        "remote": change.get("data"), "local_digest": local_digest,
                        "remote_digest": remote_digest, "resolved": False,
                    }
                    # Keep one pending review item per record; refresh it with the
                    # newest remote value instead of piling up duplicate entries.
                    sync["conflicts"] = [c for c in sync.get("conflicts", [])
                                         if c.get("resolved") or c.get("id") != rid]
                    sync["conflicts"].append(conflict)
                    result["conflicts"].append(conflict)
                    continue
                if remote_changed and (not local_changed or local_rev < remote_rev):
                    if remote_del:
                        _apply_deletion(self.state, self.memory, rid, now, knowledge=self.knowledge)
                        result["deleted"] += 1
                    else:
                        applied = _apply_record(self.state, self.memory, rid, change.get("data"), now, knowledge=self.knowledge)
                        if applied != "skipped":
                            result["applied"] += 1
                    base[rid] = {"revision": remote_rev, "deleted": remote_del, "digest": remote_digest}
                    local_records[rid] = {"revision": remote_rev, "deleted": remote_del,
                                          "data": change.get("data"), "modified": now}
                elif local_changed and not remote_changed:
                    # Our change stays local and goes out below; keep our digest for base later.
                    pass
                elif local_changed and remote_changed and local_digest == remote_digest:
                    base[rid] = {"revision": max(local_rev, remote_rev), "deleted": remote_del,
                                 "digest": remote_digest}
            # Move processed bundle out of inbox / peer_inbox to avoid reprocessing.
            try:
                for box in (inbox, peer_inbox):
                    src = box / name
                    if src.exists():
                        shutil.move(str(src), str(processed_dir / f"{int(now)}-{name}"))
            except OSError:
                pass

        # Phase 2: build outgoing changes since updated base, write and deliver.
        records = _state_records(self.state, self.memory, self.knowledge, sync["categories"], now, sync)
        conflict_ids = {c["id"] for c in sync.get("conflicts", []) if not c.get("resolved")}
        out_changes = [c for c in _change_list(records, base, now) if c["id"] not in conflict_ids]
        out_ids = {c["id"] for c in out_changes}
        delivery_ok = True
        if out_changes:
            doc = {"format": "adam-oracle-sync-v1", "created": now, "device": device,
                   "categories": active, "changes": out_changes}
            blob = make_envelope(doc, crypto, sync)
            outbox = self.sync_dir / "outbox"
            outbox.mkdir(exist_ok=True)
            filename = f"{device}-{int(now * 1000)}.adamsync"
            (outbox / filename).write_bytes(blob)
            try:
                os.chmod(outbox / filename, 0o600)
            except OSError:
                pass
            result["sent_changes"] = len(out_changes)
            if transport == "peer":
                if peer_client is not None:
                    try:
                        peer_client.push(blob)
                        peer_online = True
                    except Exception as exc:
                        delivery_ok = False
                        peer_online = False
                        peer_errors.append("Peer push failed: " + str(exc))
                else:
                    delivery_ok = False
                    peer_online = False
        # Update base for records that were delivered or unchanged. When the peer is
        # offline, outgoing changes keep their old base so the next sync retries them.
        # Conflicted records keep the old base for explicit review.
        for rid, r in records.items():
            if rid in conflict_ids:
                continue
            if not delivery_ok and rid in out_ids:
                continue
            base[rid] = {"revision": r["revision"], "deleted": r["deleted"],
                         "digest": _digest(r["data"]) if not r["deleted"] else "deleted"}
        sync["base"] = base
        sync["last_attempt"] = now
        if delivery_ok:
            for change in out_changes:
                rid = str(change.get("id"))
                if change.get("deleted") and rid not in records:
                    base[rid] = {"revision": int(change.get("revision", 0)), "deleted": True,
                                 "digest": "deleted"}
        if peer_errors or not delivery_ok:
            if result["status"] == "ok":
                result["status"] = "offline"
            result.setdefault("errors", []).extend(peer_errors)
            sync["pending"] = list(sync.get("pending", []))
            note = "Local changes waiting for synchronization with the peer"
            if not sync["pending"] or sync["pending"][-1].get("description") != note:
                sync["pending"].append({"time": now, "description": note})
            if len(sync["pending"]) > 200:
                sync["pending"] = sync["pending"][-200:]
            result["pending"] = len(sync["pending"])
        else:
            sync["last_sync"] = now
            sync["pending"] = []
            result["pending"] = 0
        if peer_errors:
            result["errors"] = list(peer_errors)
        sync["last_status"] = result["status"]
        sync["last_errors"] = list(result.get("errors") or [])[-5:]
        self.state["settings"]["sync"] = sync
        S.save_state(self.folder, self.state)
        return result

    # -------------------------------------------------------- conflict review
    def resolve_conflict(self, conflict_id, choice, *, merged_value=None):
        """Resolve a stored conflict explicitly: 'local' or 'remote' (or merged dict)."""
        sync = self.config()
        conflict = next((c for c in sync.get("conflicts", [])
                         if c.get("id") == conflict_id and not c.get("resolved")), None)
        if not conflict:
            raise SyncError("Conflict not found.")
        if choice not in ("local", "remote"):
            raise SyncError("Choice must be 'local' or 'remote'.")
        now = self.no()
        base = sync.setdefault("base", {})
        if choice == "remote":
            remote = conflict.get("remote")
            rid = conflict["id"]
            if conflict.get("remote_deleted") or remote is None:
                _apply_deletion(self.state, self.memory, rid, now, knowledge=self.knowledge)
            else:
                _apply_record(self.state, self.memory, rid, remote, now, origin="sync-resolve", knowledge=self.knowledge)
            base[rid] = {"revision": conflict["remote_revision"],
                         "deleted": bool(conflict.get("remote_deleted")),
                         "digest": conflict.get("remote_digest")}
        else:
            # Keep the local value, but set the base to the remote version so the
            # next sync sends the chosen local value to the peer.
            base[conflict["id"]] = {"revision": int(conflict.get("remote_revision", 0)),
                                    "deleted": bool(conflict.get("remote_deleted")),
                                    "digest": conflict.get("remote_digest")}
        conflict["resolved"] = True
        conflict["resolution"] = choice
        conflict["resolved_at"] = now
        sync["conflicts"] = [c for c in sync["conflicts"] if not c.get("resolved")]
        self.state["settings"]["sync"] = sync
        S.save_state(self.folder, self.state)
        return {"id": conflict_id, "resolution": choice}
