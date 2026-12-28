"""Local long-term memory: SQLite with optional FTS5, no external services.

Tables:
  facts      - user-approved personal facts (editable, deletable, deduplicated)
  conversations - searchable index of conversations (summary/title/text)
  documents  - chunks of user-indexed documents for retrieval
  chunks_fts - full-text index for documents
"""
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    norm_hash TEXT NOT NULL UNIQUE,
    tags TEXT NOT NULL DEFAULT '',
    project TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'user',
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    folder TEXT NOT NULL DEFAULT '',
    pinned INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    summary TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    updated REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    chunk_index INTEGER NOT NULL DEFAULT 0,
    content TEXT NOT NULL,
    created REAL NOT NULL,
    UNIQUE(name, chunk_index)
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_records (
    id TEXT PRIMARY KEY,
    category TEXT NOT NULL DEFAULT 'personal',
    content TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'user',
    source TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL,
    modified REAL NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    sync_status TEXT NOT NULL DEFAULT 'local',
    sensitive INTEGER NOT NULL DEFAULT 0,
    confirmed INTEGER NOT NULL DEFAULT 1,
    deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied REAL NOT NULL,
    backup TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS sync_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

RECORD_CATEGORIES = (
    "personal", "preferences", "instructions", "long_term", "projects",
    "goals", "knowledge", "summaries", "temporary",
)
CATEGORY_LABELS = {
    "personal": "Personal information",
    "preferences": "User preferences",
    "instructions": "Custom instructions",
    "long_term": "Long-term memory",
    "projects": "Projects",
    "goals": "Goals",
    "knowledge": "Knowledge collections",
    "summaries": "Conversation summaries",
    "temporary": "Temporary context",
}

FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(text, tags, project, content='facts', content_rowid='id', tokenize='unicode61');
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(content, name, content='documents', content_rowid='id', tokenize='unicode61');
CREATE TRIGGER IF NOT EXISTS facts_ai AFTER INSERT ON facts BEGIN
  INSERT INTO facts_fts(rowid, text, tags, project) VALUES (new.id, new.text, new.tags, new.project);
END;
CREATE TRIGGER IF NOT EXISTS facts_ad AFTER DELETE ON facts BEGIN
  INSERT INTO facts_fts(facts_fts, rowid, text, tags, project) VALUES('delete', old.id, old.text, old.tags, old.project);
END;
CREATE TRIGGER IF NOT EXISTS facts_au AFTER UPDATE ON facts BEGIN
  INSERT INTO facts_fts(facts_fts, rowid, text, tags, project) VALUES('delete', old.id, old.text, old.tags, old.project);
  INSERT INTO facts_fts(rowid, text, tags, project) VALUES (new.id, new.text, new.tags, new.project);
END;
CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON documents BEGIN
  INSERT INTO chunks_fts(rowid, content, name) VALUES (new.id, new.content, new.name);
END;
CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON documents BEGIN
  INSERT INTO chunks_fts(chunks_fts, rowid, content, name) VALUES('delete', old.id, old.content, old.name);
END;
"""

STOP = set("a an the and or but if then of to in on at for with from by is are was were be been "
           "i me my you your we our it its this that these those do does did can could should would "
           "what when where who how why please tell about".split())


def _norm(text):
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _hash(text):
    return hashlib.sha256(_norm(text).encode("utf-8")).hexdigest()


def _terms(text):
    return [t for t in re.findall(r"[a-z0-9_]+", (text or "").lower()) if len(t) > 1 and t not in STOP]


class MemoryStore:
    """Thread-safe local memory store. File is created with mode 0600."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        new = not self.path.exists()
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(self.path), check_same_thread=False, timeout=10)
        self.db.row_factory = sqlite3.Row
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.executescript(SCHEMA)
            self.fts = self._has_fts5()
            if self.fts:
                try:
                    self.db.executescript(FTS_SCHEMA)
                except sqlite3.Error:
                    self.fts = False
            self.db.commit()
            self._migrate_v2()
        if new or True:
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass

    # ----------------------------------------------------- v2 migration
    def _open_connection(self):
        self.db = sqlite3.connect(str(self.path), check_same_thread=False, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self.fts = self._has_fts5()
        if self.fts:
            try:
                self.db.executescript(FTS_SCHEMA)
            except sqlite3.Error:
                self.fts = False
        self.db.commit()

    def schema_version(self):
        with self.lock:
            row = self.db.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
            return int(row["v"] or 1)

    def _migrate_v2(self):
        """Create v2 record store and copy legacy facts once. Keeps a backup."""
        row = self.db.execute("SELECT version FROM schema_migrations WHERE version=2").fetchone()
        if row:
            return
        backup = self.path.with_name(self.path.name + ".pre-v2.bak")
        try:
            dest = sqlite3.connect(str(backup))
            try:
                self.db.backup(dest)
            finally:
                dest.close()
            os.chmod(backup, 0o600)
        except Exception:
            backup = None
        facts = self.db.execute("SELECT * FROM facts ORDER BY id").fetchall()
        for f in facts:
            rid = f"fact-{f['id']}"
            exists = self.db.execute("SELECT 1 FROM memory_records WHERE id=?", (rid,)).fetchone()
            if exists:
                continue
            tag_text = (f["tags"] or "").lower()
            if "pref" in tag_text:
                category = "preferences"
            elif "goal" in tag_text:
                category = "goals"
            elif "project" in tag_text:
                category = "projects"
            elif "summary" in tag_text:
                category = "summaries"
            else:
                category = "personal"
            self.db.execute(
                "INSERT INTO memory_records(id, category, content, origin, source, created, modified, "
                "revision, sync_status, sensitive, confirmed, deleted) VALUES(?,?,?,?,?,?,?,?,?,?,?,0)",
                (rid, category, f["text"], "legacy-fact", f"fact:{f['id']}", float(f["created"]),
                 float(f["updated"]), 1, "local", 0, 1))
        self.db.execute("INSERT INTO schema_migrations(version, applied, backup) VALUES(2,?,?)",
                        (time.time(), str(backup or "")))
        self.db.commit()

    def migration_info(self):
        with self.lock:
            rows = [dict(r) for r in self.db.execute("SELECT * FROM schema_migrations ORDER BY version")]
        return {"version": self.schema_version(), "migrations": rows}

    def rollback_migration(self, version=2):
        """Restore the database backup made before migration `version`.
        Refuses when no backup exists so data is never lost silently."""
        with self.lock:
            row = self.db.execute("SELECT backup FROM schema_migrations WHERE version=?", (version,)).fetchone()
            if not row or not row["backup"]:
                raise ValueError("No migration backup found.")
            backup = Path(row["backup"])
            if not backup.exists():
                raise ValueError("Migration backup file is missing.")
            try:
                self.db.commit()
                self.db.close()
            except sqlite3.Error:
                pass
            import shutil
            safety = self.path.with_name(self.path.name + ".pre-rollback.bak")
            try:
                shutil.copy2(self.path, safety)
            except OSError:
                pass
            shutil.copy2(backup, self.path)
            for suffix in ("-wal", "-shm"):
                side = Path(str(self.path) + suffix)
                if side.exists():
                    side.unlink()
            self._open_connection()
        return True

    def _has_fts5(self):
        try:
            self.db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS _fts_probe USING fts5(x)")
            self.db.execute("DROP TABLE IF EXISTS _fts_probe")
            return True
        except sqlite3.Error:
            return False

    def close(self):
        with self.lock:
            try:
                self.db.commit()
                self.db.close()
            except sqlite3.Error:
                pass

    # ------------------------------------------------------------------ facts
    def add_fact(self, text, tags="", project="", source="user", updated=None):
        """Add a fact. Duplicate text is skipped (or refreshed if updated is newer)."""
        text = (text or "").strip()
        if not text:
            raise ValueError("Memory text cannot be empty.")
        if len(text) > 4000:
            raise ValueError("Memory text is too long (max 4000 characters).")
        now = time.time()
        h = _hash(text)
        with self.lock:
            row = self.db.execute("SELECT id, updated FROM facts WHERE norm_hash=?", (h,)).fetchone()
            if row:
                if updated and float(updated) > float(row["updated"]):
                    self.db.execute("UPDATE facts SET updated=?, source=?, tags=COALESCE(NULLIF(?,''),tags),"
                                    " project=COALESCE(NULLIF(?,''),project) WHERE id=?",
                                    (float(updated), source, tags or "", project or "", row["id"]))
                    self.db.commit()
                    self._sync_legacy_fact_record(row["id"])
                    return row["id"], "updated"
                return row["id"], "duplicate"
            cur = self.db.execute(
                "INSERT INTO facts(text, norm_hash, tags, project, source, created, updated) VALUES(?,?,?,?,?,?,?)",
                (text, h, tags or "", project or "", source, now, float(updated or now)))
            fid = cur.lastrowid
            self.db.commit()
            self._sync_legacy_fact_record(fid)
            return fid, "added"

    def _sync_legacy_fact_record(self, fid):
        """Keep the v2 memory record for a legacy fact in step with the facts table."""
        row = self.db.execute("SELECT * FROM facts WHERE id=?", (fid,)).fetchone()
        if not row:
            return
        tag_text = (row["tags"] or "").lower()
        category = ("preferences" if "pref" in tag_text else "goals" if "goal" in tag_text else
                    "projects" if "project" in tag_text else
                    "summaries" if "summary" in tag_text else "personal")
        rid = f"fact-{fid}"
        source = str(row["source"] or "user")
        imported = source.startswith("import:")
        origin = source if imported else "legacy-fact"
        confirmed = 0 if imported else 1
        existing = self.db.execute("SELECT * FROM memory_records WHERE id=?", (rid,)).fetchone()
        if existing:
            if (existing["content"] != row["text"] or existing["category"] != category
                    or existing["origin"] != origin):
                self.db.execute("UPDATE memory_records SET content=?, category=?, origin=?, source=?, "
                                "confirmed=?, modified=?, revision=revision+1 WHERE id=?",
                                (row["text"], category, origin, source, confirmed,
                                 float(row["updated"]), rid))
        else:
            self.db.execute(
                "INSERT INTO memory_records(id, category, content, origin, source, created, modified, "
                "revision, sync_status, sensitive, confirmed, deleted) VALUES(?,?,?,?,?,?,?,?,?,?,?,0)",
                (rid, category, row["text"], origin, source, float(row["created"]),
                 float(row["updated"]), 1, "local", 0, confirmed))
        self.db.commit()

    def update_fact(self, fid, text=None, tags=None, project=None):
        with self.lock:
            row = self.db.execute("SELECT * FROM facts WHERE id=?", (fid,)).fetchone()
            if not row:
                raise ValueError("Memory item not found.")
            new_text = row["text"] if text is None else (text or "").strip()
            if not new_text:
                raise ValueError("Memory text cannot be empty.")
            if len(new_text) > 4000:
                raise ValueError("Memory text is too long (max 4000 characters).")
            h = _hash(new_text)
            clash = self.db.execute("SELECT id FROM facts WHERE norm_hash=? AND id<>?", (h, fid)).fetchone()
            if clash:
                raise ValueError("Another memory item already has this text.")
            self.db.execute("UPDATE facts SET text=?, norm_hash=?, tags=?, project=?, updated=? WHERE id=?",
                            (new_text, h, row["tags"] if tags is None else tags,
                             row["project"] if project is None else project, time.time(), fid))
            self.db.commit()
            self._sync_legacy_fact_record(fid)
            return True

    def delete_fact(self, fid):
        with self.lock:
            cur = self.db.execute("DELETE FROM facts WHERE id=?", (fid,))
            self.db.execute("UPDATE memory_records SET deleted=1, modified=?, revision=revision+1 "
                            "WHERE id=?", (time.time(), f"fact-{fid}"))
            self.db.commit()
            return cur.rowcount > 0

    def list_facts(self, project=None):
        with self.lock:
            if project:
                rows = self.db.execute("SELECT * FROM facts WHERE project=? ORDER BY updated DESC", (project,)).fetchall()
            else:
                rows = self.db.execute("SELECT * FROM facts ORDER BY updated DESC").fetchall()
            return [dict(r) for r in rows]

    def _fact_rows(self, query, limit):
        terms = _terms(query)
        if not terms:
            return []
        with self.lock:
            if self.fts:
                q = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms[:12])
                try:
                    rows = self.db.execute(
                        "SELECT f.*, bm25(facts_fts) AS rank FROM facts_fts JOIN facts f ON f.id=facts_fts.rowid "
                        "WHERE facts_fts MATCH ? ORDER BY rank LIMIT ?", (q, max(limit * 3, 12))).fetchall()
                    return [dict(r) for r in rows]
                except sqlite3.Error:
                    pass
            rows = self.db.execute("SELECT * FROM facts ORDER BY updated DESC").fetchall()
        scored = []
        for r in rows:
            hay = _norm(r["text"] + " " + r["tags"] + " " + r["project"])
            overlap = sum(1 for t in terms if t in hay)
            if overlap:
                scored.append((overlap, r))
        scored.sort(key=lambda x: (-x[0], -x[1]["updated"]))
        return [dict(r) for _, r in scored[:max(limit * 3, 12)]]

    def search_facts(self, query, limit=4):
        rows = self._fact_rows(query, limit)
        return rows[:limit]

    def retrieve(self, query, limit=4, max_chars=900):
        """Return the most relevant approved facts, bounded for prompt use."""
        if limit <= 0:
            return []
        out, used = [], 0
        for r in self.search_facts(query, limit):
            text = r["text"].strip()
            if used + len(text) > max_chars:
                continue
            out.append({"id": r["id"], "text": text, "source": r["source"]})
            used += len(text)
        return out

    # --------------------------------------------------------- conversations
    def index_conversation(self, cid, title, messages, updated, folder="", pinned=False, archived=False, summary=""):
        text = "\n".join(f"{m.get('role')}: {m.get('content', '')}" for m in messages)
        with self.lock:
            self.db.execute(
                "INSERT INTO conversations(id,title,folder,pinned,archived,summary,text,updated) VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET title=excluded.title, folder=excluded.folder, pinned=excluded.pinned, "
                "archived=excluded.archived, summary=excluded.summary, text=excluded.text, updated=excluded.updated",
                (str(cid), str(title), str(folder or ""), int(bool(pinned)), int(bool(archived)),
                 str(summary or ""), text, float(updated or 0)))
            self.db.commit()

    def search_conversations(self, query, limit=30):
        query = (query or "").strip()
        with self.lock:
            rows = self.db.execute("SELECT id,title FROM conversations ORDER BY updated DESC").fetchall() if not query else None
            if query:
                like = "%" + query.replace("%", "").replace("_", "").lower() + "%"
                rows = self.db.execute(
                    "SELECT id,title FROM conversations WHERE lower(title) LIKE ? OR lower(text) LIKE ? "
                    "ORDER BY updated DESC LIMIT ?", (like, like, limit)).fetchall()
            return [dict(r) for r in (rows or [])]

    def delete_conversation(self, cid):
        with self.lock:
            self.db.execute("DELETE FROM conversations WHERE id=?", (str(cid),))
            self.db.commit()

    # ------------------------------------------------------------- documents
    def index_document(self, name, text, chunk_size=1200, overlap=150):
        text = (text or "").strip()
        if not text:
            raise ValueError("Document is empty.")
        name = (name or "document").strip()[:200]
        chunks = []
        pos = 0
        while pos < len(text):
            chunks.append(text[pos:pos + chunk_size])
            if pos + chunk_size >= len(text):
                break
            pos += chunk_size - overlap
        chunks = chunks[:400]
        now = time.time()
        with self.lock:
            self.db.execute("DELETE FROM documents WHERE name=?", (name,))
            for i, ch in enumerate(chunks):
                self.db.execute("INSERT INTO documents(name, chunk_index, content, created) VALUES(?,?,?,?)",
                                (name, i, ch, now))
            self.db.commit()
        return len(chunks)

    def list_documents(self):
        with self.lock:
            rows = self.db.execute("SELECT name, COUNT(*) AS chunks, MAX(created) AS created FROM documents "
                                   "GROUP BY name ORDER BY created DESC").fetchall()
            return [dict(r) for r in rows]

    def delete_document(self, name):
        with self.lock:
            cur = self.db.execute("DELETE FROM documents WHERE name=?", (name,))
            self.db.commit()
            return cur.rowcount

    def search_documents(self, query, limit=4):
        terms = _terms(query)
        if not terms:
            return []
        with self.lock:
            if self.fts:
                q = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms[:10])
                try:
                    rows = self.db.execute(
                        "SELECT d.name, d.chunk_index, d.content, bm25(chunks_fts) AS rank FROM chunks_fts "
                        "JOIN documents d ON d.id=chunks_fts.rowid WHERE chunks_fts MATCH ? ORDER BY rank LIMIT ?",
                        (q, limit)).fetchall()
                    return [dict(r) for r in rows]
                except sqlite3.Error:
                    pass
            rows = self.db.execute("SELECT * FROM documents").fetchall()
        scored = []
        for r in rows:
            hay = _norm(r["content"] + " " + r["name"])
            overlap = sum(1 for t in terms if t in hay)
            if overlap:
                scored.append((overlap, r))
        scored.sort(key=lambda x: -x[0])
        return [dict(r) for _, r in scored[:limit]]

    # -------------------------------------------------- export / import / sync
    def export_data(self):
        with self.lock:
            facts = self.list_facts()
            docs = self.db.execute("SELECT name, chunk_index, content, created FROM documents ORDER BY id").fetchall()
            convs = self.db.execute("SELECT * FROM conversations ORDER BY updated").fetchall()
        return {
            "format": "adam-oracle-memory-v1",
            "exported": time.time(),
            "facts": [{k: f[k] for k in ("text", "tags", "project", "source", "created", "updated")} for f in facts],
            "documents": [dict(d) for d in docs],
            "conversations": [dict(c) for c in convs],
        }

    def import_data(self, data, prefer="newest"):
        """Merge an export. Duplicate facts are skipped; newer versions win."""
        if not isinstance(data, dict) or data.get("format") != "adam-oracle-memory-v1":
            raise ValueError("Not an ADAM/ORACLE memory export.")
        counts = {"added": 0, "updated": 0, "duplicate": 0, "conversations": 0}
        for f in data.get("facts", []):
            if not isinstance(f, dict) or not isinstance(f.get("text"), str):
                continue
            try:
                _, status = self.add_fact(f["text"], f.get("tags", ""), f.get("project", ""),
                                          f.get("source", "import"), updated=f.get("updated"))
                counts[status] = counts.get(status, 0) + 1
            except ValueError:
                continue
        for c in data.get("conversations", []):
            if isinstance(c, dict) and c.get("id") is not None:
                with self.lock:
                    row = self.db.execute("SELECT updated FROM conversations WHERE id=?", (str(c["id"]),)).fetchone()
                if row and prefer == "newest" and float(c.get("updated", 0)) <= float(row["updated"]):
                    continue
                with self.lock:
                    self.db.execute(
                        "INSERT INTO conversations(id,title,folder,pinned,archived,summary,text,updated) VALUES(?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(id) DO UPDATE SET title=excluded.title, folder=excluded.folder, pinned=excluded.pinned, "
                        "archived=excluded.archived, summary=excluded.summary, text=excluded.text, updated=excluded.updated",
                        (str(c["id"]), str(c.get("title", "")), str(c.get("folder", "")), int(c.get("pinned", 0)),
                         int(c.get("archived", 0)), str(c.get("summary", "")), str(c.get("text", "")),
                         float(c.get("updated", 0))))
                    self.db.commit()
                    counts["conversations"] += 1
        by_name = {}
        for d in data.get("documents", []):
            if isinstance(d, dict) and isinstance(d.get("content"), str):
                by_name.setdefault(str(d.get("name", "document")), []).append(d)
        for name, items in by_name.items():
            items.sort(key=lambda x: int(x.get("chunk_index", 0)))
            with self.lock:
                exists = self.db.execute("SELECT COUNT(*) FROM documents WHERE name=?", (name,)).fetchone()[0]
            if not exists:
                with self.lock:
                    for i, d in enumerate(items):
                        self.db.execute("INSERT OR IGNORE INTO documents(name,chunk_index,content,created) VALUES(?,?,?,?)",
                                        (name, i, d["content"], float(d.get("created", time.time()))))
                    self.db.commit()
        return counts

    # -------------------------------------------------- v2 memory records
    def add_record(self, content, category="personal", *, origin="user", source="",
                   sensitive=False, confirmed=True, record_id=None, created=None,
                   modified=None, sync_status="local", revision=1, deleted=False):
        content = (content or "").strip()
        if not content:
            raise ValueError("Memory text cannot be empty.")
        if len(content) > 4000:
            raise ValueError("Memory text is too long (max 4000 characters).")
        if category not in RECORD_CATEGORIES:
            raise ValueError("Unknown memory category: " + str(category))
        now = time.time()
        rid = record_id or ("mem-" + hashlib.sha1(f"{content}|{now}|{time.time_ns()}".encode()).hexdigest()[:16])
        with self.lock:
            exists = self.db.execute("SELECT 1 FROM memory_records WHERE id=?", (rid,)).fetchone()
            if exists:
                raise ValueError("A memory record with this ID already exists.")
            self.db.execute(
                "INSERT INTO memory_records(id, category, content, origin, source, created, modified, "
                "revision, sync_status, sensitive, confirmed, deleted) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid, category, content, origin or "user", source or "", float(created or now),
                 float(modified or now), int(revision), sync_status or "local", int(bool(sensitive)),
                 int(bool(confirmed)), int(bool(deleted))))
            self.db.commit()
        return rid

    def get_record(self, rid, include_deleted=False):
        with self.lock:
            row = self.db.execute("SELECT * FROM memory_records WHERE id=?", (rid,)).fetchone()
            if not row or (row["deleted"] and not include_deleted):
                return None
            return dict(row)

    def update_record(self, rid, content=None, category=None, *, source=None, sensitive=None,
                      confirmed=None, sync_status="local", modified=None):
        with self.lock:
            row = self.db.execute("SELECT * FROM memory_records WHERE id=?", (rid,)).fetchone()
            if not row or row["deleted"]:
                raise ValueError("Memory record not found.")
            new_content = row["content"] if content is None else (content or "").strip()
            if not new_content:
                raise ValueError("Memory text cannot be empty.")
            if len(new_content) > 4000:
                raise ValueError("Memory text is too long (max 4000 characters).")
            new_cat = row["category"] if category is None else category
            if new_cat not in RECORD_CATEGORIES:
                raise ValueError("Unknown memory category: " + str(new_cat))
            self.db.execute(
                "UPDATE memory_records SET content=?, category=?, source=?, sensitive=?, confirmed=?, "
                "modified=?, revision=revision+1, sync_status=? WHERE id=?",
                (new_content, new_cat, row["source"] if source is None else source,
                 row["sensitive"] if sensitive is None else int(bool(sensitive)),
                 row["confirmed"] if confirmed is None else int(bool(confirmed)),
                 float(modified or time.time()), sync_status or "local", rid))
            self.db.commit()
        return self.get_record(rid)

    def delete_record(self, rid, *, sync_status="local"):
        """Delete a record. Keep a deletion marker for sync when requested."""
        with self.lock:
            row = self.db.execute("SELECT 1 FROM memory_records WHERE id=?", (rid,)).fetchone()
            if not row:
                return False
            self.db.execute("UPDATE memory_records SET deleted=1, modified=?, revision=revision+1, "
                            "sync_status=? WHERE id=?", (time.time(), sync_status or "local", rid))
            self.db.commit()
        return True

    def list_records(self, category=None, *, include_unconfirmed=True, include_deleted=False):
        with self.lock:
            clauses, params = [], []
            if category:
                clauses.append("category=?")
                params.append(category)
            if not include_deleted:
                clauses.append("deleted=0")
            if not include_unconfirmed:
                clauses.append("confirmed=1")
            where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            rows = self.db.execute("SELECT * FROM memory_records" + where +
                                   " ORDER BY modified DESC", params).fetchall()
            return [dict(r) for r in rows]

    def search_records(self, query, *, categories=None, limit=4, max_chars=900, confirmed_only=True):
        """Retrieve only relevant, confirmed records, bounded for prompt use."""
        terms = _terms(query)
        if not terms or limit <= 0:
            return []
        rows = self.list_records(include_unconfirmed=not confirmed_only)
        if categories:
            cats = set(categories)
            rows = [r for r in rows if r["category"] in cats]
        scored = []
        qlow = _norm(query)
        for r in rows:
            hay = _norm(r["content"] + " " + r["category"] + " " + r["source"])
            overlap = sum(1 for t in set(terms) if t in hay)
            if overlap:
                score = overlap + (0.5 if len(qlow) > 8 and qlow in _norm(r["content"]) else 0)
                if r["category"] == "instructions":
                    score += 0.2
                scored.append((score, r["modified"], r))
        scored.sort(key=lambda x: (-x[0], -x[1]))
        out, used = [], 0
        for _, _, r in scored:
            text = r["content"].strip()
            if used + len(text) > max_chars:
                continue
            out.append({"id": r["id"], "text": text, "content": text, "category": r["category"],
                        "source": r["source"], "origin": r["origin"], "modified": r["modified"],
                        "sensitive": bool(r["sensitive"]), "revision": r["revision"]})
            used += len(text)
            if len(out) >= limit:
                break
        return out

    def extract_memory_candidates(self, messages, *, origin="conversation"):
        """Deterministic local candidates for review. Never auto-confirms.
        Looks for explicit user statements such as 'remember that ...'.
        """
        out = []
        seen = set()
        for m in messages or []:
            if m.get("role") != "user":
                continue
            for sentence in re.split(r"(?<=[.!?])\s+|\n+", m.get("content", "")):
                s = sentence.strip()
                low = s.lower()
                if low.startswith(("remember that ", "remember ", "note that ", "my name is ",
                                   "i prefer ", "i like ", "i am allergic")):
                    s = re.sub(r"^(remember that|remember|note that)\s+", "", s, flags=re.I).strip()
                    if 3 <= len(s) <= 500 and s.lower() not in seen:
                        seen.add(s.lower())
                        sensitive = bool(re.search(r"password|secret|token|ssn|social security|credit card|allerg", s, re.I))
                        out.append({"content": s, "category": "preferences" if "prefer" in low or "like" in low else "personal",
                                    "origin": origin, "source": "automatic candidate", "sensitive": sensitive,
                                    "confirmed": False})
        return out

    def review_candidates(self, candidates):
        """Return candidates with a status, never saving them."""
        existing = {_norm(r["content"]) for r in self.list_records(include_unconfirmed=False)}
        out = []
        for c in candidates or []:
            out.append({**c, "duplicate": _norm(c.get("content", "")) in existing,
                        "needs_review": True})
        return out

    def sync_meta(self, key=None, value=None):
        with self.lock:
            if key is None:
                return {r["key"]: r["value"] for r in self.db.execute("SELECT key, value FROM sync_state")}
            if value is None:
                row = self.db.execute("SELECT value FROM sync_state WHERE key=?", (key,)).fetchone()
                return row["value"] if row else None
            self.db.execute("INSERT INTO sync_state(key, value) VALUES(?,?) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
            self.db.commit()
            return str(value)

    def export_records(self):
        return self.list_records(include_unconfirmed=True, include_deleted=True)

    def import_records(self, records, *, force=False):
        """Merge records by stable ID. Newer modified wins; conflicts are reported.
        force=True applies the incoming record even when its revision is not higher
        (used only after the user explicitly resolves a sync conflict)."""
        counts = {"added": 0, "updated": 0, "skipped": 0, "conflicts": []}
        for rec in records or []:
            if not isinstance(rec, dict) or not rec.get("id") or "content" not in rec:
                continue
            with self.lock:
                cur = self.db.execute("SELECT * FROM memory_records WHERE id=?", (rec["id"],)).fetchone()
            try:
                if cur is None:
                    self.add_record(rec.get("content", ""), rec.get("category", "personal"),
                                    origin=rec.get("origin", "import"), source=rec.get("source", ""),
                                    sensitive=rec.get("sensitive", False), confirmed=rec.get("confirmed", True),
                                    record_id=rec["id"], created=rec.get("created"),
                                    modified=rec.get("modified"), sync_status=rec.get("sync_status", "synced"),
                                    revision=rec.get("revision", 1), deleted=rec.get("deleted", False))
                    counts["added"] += 1
                else:
                    incoming_rev = int(rec.get("revision", 1))
                    local_rev = int(cur["revision"])
                    if force:
                        incoming_rev = max(incoming_rev, local_rev)
                    if force or incoming_rev > local_rev:
                        self.db.execute(
                            "UPDATE memory_records SET category=?, content=?, origin=?, source=?, created=?, "
                            "modified=?, revision=?, sync_status=?, sensitive=?, confirmed=?, deleted=? WHERE id=?",
                            (rec.get("category", cur["category"]), rec.get("content", ""), rec.get("origin", cur["origin"]),
                             rec.get("source", cur["source"]), float(rec.get("created", cur["created"])),
                             float(rec.get("modified", cur["modified"])), incoming_rev, "synced",
                             int(bool(rec.get("sensitive", False))), int(bool(rec.get("confirmed", True))),
                             int(bool(rec.get("deleted", False))), rec["id"]))
                        self.db.commit()
                        counts["updated"] += 1
                    else:
                        counts["skipped"] += 1
            except ValueError as exc:
                counts["conflicts"].append({"id": rec.get("id"), "error": str(exc)})
        return counts

    def backup(self, dest):
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self.lock:
            target = sqlite3.connect(str(dest))
            try:
                self.db.backup(target)
            finally:
                target.close()
        try:
            os.chmod(dest, 0o600)
        except OSError:
            pass
        return dest

    def stats(self):
        with self.lock:
            return {
                "facts": self.db.execute("SELECT COUNT(*) FROM facts").fetchone()[0],
                "records": self.db.execute("SELECT COUNT(*) FROM memory_records WHERE deleted=0").fetchone()[0],
                "schema_version": int(self.db.execute("SELECT COALESCE(MAX(version),1) FROM schema_migrations").fetchone()[0]),
                "conversations": self.db.execute("SELECT COUNT(*) FROM conversations").fetchone()[0],
                "documents": self.db.execute("SELECT COUNT(DISTINCT name) FROM documents").fetchone()[0],
                "fts5": bool(self.fts),
            }
