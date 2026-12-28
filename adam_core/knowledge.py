"""Local knowledge collections and lightweight lexical retrieval.

No embedding models are downloaded. Documents are chunked, indexed with
SQLite FTS5 (or a simple term-overlap fallback), deduplicated by SHA-256,
versioned, and originals are preserved in a private folder. Retrieved
passages carry source attribution. Nothing is sent anywhere.
"""
import hashlib
import mimetypes
import os
import re
import shutil
import sqlite3
import threading
import time
from pathlib import Path

import assistant_tools as AT

COLLECTIONS = [
    "Football Recruiting", "Athletic Performance System (APS)",
    "Nutrition and Recovery System (NRS)", "Schoolwork",
    "Linux and Computers", "Personal Projects", "General Knowledge",
]

SUPPORTED_EXT = {".txt", ".md", ".pdf", ".docx", ".xlsx", ".csv", ".pptx", ".odt", ".tsv", ".log"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS collections (
    name TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    collection TEXT NOT NULL,
    name TEXT NOT NULL,
    original_name TEXT NOT NULL,
    original_path TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL,
    ext TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,
    content TEXT NOT NULL,
    start_char INTEGER NOT NULL DEFAULT 0,
    UNIQUE(doc_id, chunk_index)
);
CREATE TABLE IF NOT EXISTS documents_fts (
    content, name, UNINDEXED
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

STOP = set("a an the and or but if then of to in on at for with from by is are was were be been "
           "i me my you your we our it its this that these those do does did can could should would "
           "what when where who how why please tell about".split())


def _norm(text):
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _terms(text):
    return [t for t in re.findall(r"[a-z0-9_]+", (text or "").lower()) if len(t) > 1 and t not in STOP]


def _sha_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _sha_text(text):
    return hashlib.sha256((text or "").encode("utf-8", errors="replace")).hexdigest()


def chunk_text(text, size=1100, overlap=150):
    """Split text into overlapping chunks, preferring paragraph boundaries."""
    text = (text or "").strip()
    if not text:
        return []
    chunks, pos, n = [], 0, len(text)
    while pos < n and len(chunks) < 600:
        end = min(n, pos + size)
        if end < n:
            for sep in ("\n\n", "\n", ". "):
                cut = text.rfind(sep, pos + size // 2, end)
                if cut > pos:
                    end = cut + len(sep)
                    break
        piece = text[pos:end].strip()
        if piece:
            chunks.append({"content": piece, "start_char": pos})
        if end >= n:
            break
        pos = max(pos + 1, end - overlap)
    return chunks


class KnowledgeStore:
    """SQLite-backed knowledge collections. Thread-safe, local only."""

    def __init__(self, folder):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.originals = self.folder / "originals"
        self.originals.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.originals, 0o700)
        except OSError:
            pass
        self.path = self.folder / "knowledge.db"
        self.lock = threading.RLock()
        new = not self.path.exists()
        self.db = sqlite3.connect(str(self.path), check_same_thread=False, timeout=10)
        self.db.row_factory = sqlite3.Row
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.executescript(SCHEMA)
            self.fts = self._has_fts5()
            if self.fts:
                try:
                    self.db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5("
                                    "content, name, content='', tokenize='unicode61')")
                except sqlite3.Error:
                    self.fts = False
            now = time.time()
            existing = {r["name"] for r in self.db.execute("SELECT name FROM collections")}
            for name in COLLECTIONS:
                if name not in existing:
                    self.db.execute("INSERT INTO collections(name, enabled, created) VALUES(?,1,?)",
                                    (name, now))
            self.db.commit()
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _has_fts5(self):
        try:
            self.db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS _kprobe USING fts5(x)")
            self.db.execute("DROP TABLE IF EXISTS _kprobe")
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

    # ------------------------------------------------------------ collections
    def list_collections(self, enabled_only=False):
        with self.lock:
            rows = self.db.execute(
                "SELECT c.name, c.enabled, c.created, "
                "(SELECT COUNT(*) FROM documents d WHERE d.collection=c.name) AS documents "
                "FROM collections c ORDER BY c.name").fetchall()
        out = [dict(r) for r in rows]
        return [r for r in out if r["enabled"]] if enabled_only else out

    def add_collection(self, name):
        name = (name or "").strip()[:80]
        if not name:
            raise ValueError("Collection name is empty.")
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO collections(name, enabled, created) VALUES(?,1,?)",
                            (name, time.time()))
            self.db.commit()
        return name

    def set_collection_enabled(self, name, enabled):
        with self.lock:
            cur = self.db.execute("UPDATE collections SET enabled=? WHERE name=?",
                                  (1 if enabled else 0, name))
            self.db.commit()
        if not cur.rowcount:
            raise ValueError("Collection not found.")
        return True

    def delete_collection(self, name):
        with self.lock:
            docs = [r["id"] for r in self.db.execute("SELECT id FROM documents WHERE collection=?", (name,))]
            for doc_id in docs:
                self._delete_doc_locked(doc_id)
            cur = self.db.execute("DELETE FROM collections WHERE name=?", (name,))
            self.db.commit()
        return cur.rowcount > 0

    def _delete_doc_locked(self, doc_id):
        if self.fts:
            try:
                rows = self.db.execute(
                    "SELECT c.rowid AS chunk_rowid, c.content AS chunk_content, d.name AS doc_name "
                    "FROM chunks c JOIN documents d ON d.id=c.doc_id WHERE c.doc_id=?", (doc_id,)).fetchall()
                for r in rows:
                    self.db.execute("INSERT INTO chunks_fts(chunks_fts, rowid, content, name) "
                                    "VALUES('delete', ?, ?, ?)", (r["chunk_rowid"], r["chunk_content"], r["doc_name"]))
            except sqlite3.Error:
                pass
        self.db.execute("DELETE FROM chunks WHERE doc_id=?", (doc_id,))
        self.db.execute("DELETE FROM documents WHERE id=?", (doc_id,))

    # -------------------------------------------------------------- documents
    def ingest_file(self, path, collection="General Knowledge", *, name=None):
        """Index a document. Returns dict with duplicate/version info.

        The original file is copied to the private originals folder. If the
        same content is already indexed, it is reported as a duplicate. If a
        document with the same name has new content, a new version is created
        while the earlier record and original are kept.
        """
        p = Path(path).expanduser()
        if not p.is_file():
            raise ValueError("Choose an existing file.")
        ext = p.suffix.lower()
        if ext not in SUPPORTED_EXT:
            raise ValueError("Unsupported knowledge format: " + (ext or "no extension"))
        collection = self.add_collection(collection)
        try:
            text = AT.text_read(p)
        except Exception as exc:
            raise ValueError(f"Cannot read {p.name}: {exc}") from exc
        if not (text or "").strip():
            raise ValueError("No readable text found in the document.")
        sha = _sha_file(p)

        with self.lock:
            enabled = self.db.execute("SELECT enabled FROM collections WHERE name=?",
                                      (collection,)).fetchone()
            if enabled is not None and not enabled["enabled"]:
                # Still allow indexing into a disabled collection; retrieval is blocked.
                pass
            dup = self.db.execute("SELECT d.*, c.enabled FROM documents d JOIN collections c "
                                  "ON c.name=d.collection WHERE d.sha256=?", (sha,)).fetchone()
            if dup:
                return {"status": "duplicate", "doc_id": dup["id"], "collection": dup["collection"],
                        "name": dup["name"], "version": dup["version"], "chunks": 0,
                        "sha256": sha}
            display = (name or p.name).strip()[:200]
            prev = self.db.execute(
                "SELECT MAX(version) AS v FROM documents WHERE collection=? AND name=?",
                (collection, display)).fetchone()
            version = int(prev["v"] or 0) + 1
            doc_id = "doc-" + hashlib.sha1((collection + "|" + display + "|" + sha).encode()).hexdigest()[:14]
            original_path = self.originals / f"{doc_id}-v{version}{ext}"
            shutil.copy2(p, original_path)
            try:
                os.chmod(original_path, 0o600)
            except OSError:
                pass
            now = time.time()
            self.db.execute(
                "INSERT INTO documents(id, collection, name, original_name, original_path, sha256, ext, version, created, updated) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (doc_id, collection, display, p.name[:200], str(original_path), sha, ext, version, now, now))
            chunks = chunk_text(text)
            for i, ch in enumerate(chunks):
                cur = self.db.execute(
                    "INSERT INTO chunks(doc_id, chunk_index, content, start_char) VALUES(?,?,?,?)",
                    (doc_id, i, ch["content"], ch["start_char"]))
                if self.fts:
                    try:
                        self.db.execute("INSERT INTO chunks_fts(rowid, content, name) VALUES(?,?,?)",
                                        (cur.lastrowid, ch["content"], display))
                    except sqlite3.Error:
                        pass
            self.db.commit()
        return {"status": "added" if version == 1 else "new_version", "doc_id": doc_id,
                "collection": collection, "name": display, "version": version,
                "chunks": len(chunks), "sha256": sha, "original_path": str(original_path)}

    def ingest_bytes(self, name, collection, ext, data):
        """Ingest a synced document from bytes using the same private original store."""
        import tempfile
        suffix = ext if str(ext or "").startswith(".") else "." + str(ext or "md")
        with tempfile.NamedTemporaryFile("wb", suffix=suffix, delete=False) as tf:
            tf.write(data)
            tmp = tf.name
        try:
            return self.ingest_file(tmp, collection, name=name)
        finally:
            try:
                Path(tmp).unlink(missing_ok=True)
            except OSError:
                pass

    def export_document_bytes(self, doc_id, max_bytes=8 * 1024 * 1024):
        """Return (record, original bytes or None) for encrypted sync."""
        with self.lock:
            row = self.db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
            if not row:
                return None, None
            rec = dict(row)
        p = Path(rec.get("original_path") or "")
        if p.is_file() and p.stat().st_size <= max_bytes:
            try:
                return rec, p.read_bytes()
            except OSError:
                pass
        return rec, None

    def list_documents(self, collection=None):
        with self.lock:
            if collection:
                rows = self.db.execute(
                    "SELECT * FROM documents WHERE collection=? ORDER BY name, version DESC",
                    (collection,)).fetchall()
            else:
                rows = self.db.execute("SELECT * FROM documents ORDER BY collection, name, version DESC").fetchall()
            return [dict(r) for r in rows]

    def delete_document(self, doc_id):
        with self.lock:
            cur = self.db.execute("SELECT 1 FROM documents WHERE id=?", (doc_id,)).fetchone()
            if not cur:
                return False
            self._delete_doc_locked(doc_id)
            self.db.commit()
        return True

    def document_chunks(self, doc_id):
        with self.lock:
            rows = self.db.execute(
                "SELECT chunk_index, content, start_char FROM chunks WHERE doc_id=? ORDER BY chunk_index",
                (doc_id,)).fetchall()
            return [dict(r) for r in rows]

    # -------------------------------------------------------------- retrieval
    def _candidate_chunks(self, query_terms, enabled_collections=None, limit=40):
        with self.lock:
            sql = ("SELECT c.rowid AS rid, c.doc_id, c.chunk_index, c.content, d.name, d.collection, "
                   "d.version, d.sha256, d.updated, c.start_char, col.enabled "
                   "FROM chunks c JOIN documents d ON d.id=c.doc_id "
                   "JOIN collections col ON col.name=d.collection")
            params = []
            clauses = ["col.enabled=1"]
            if enabled_collections:
                marks = ",".join("?" * len(enabled_collections))
                clauses.append(f"d.collection IN ({marks})")
                params.extend(list(enabled_collections))
            sql += " WHERE " + " AND ".join(clauses)
            rows = []
            if self.fts and query_terms:
                q = " OR ".join('"' + t.replace('"', '""') + '"' for t in query_terms[:10])
                try:
                    fts_rows = self.db.execute(
                        sql + " AND c.rowid IN (SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ?)",
                        params + [q]).fetchall()
                    rows = [dict(r) for r in fts_rows]
                except sqlite3.Error:
                    rows = []
            if not rows:
                rows = [dict(r) for r in self.db.execute(sql + " LIMIT 5000", params).fetchall()]
        return rows

    def retrieve(self, query, *, limit=3, max_chars=1800, collections=None):
        """Return the most relevant passages with source attribution."""
        terms = _terms(query)
        if not terms or limit <= 0:
            return []
        enabled = None
        if collections:
            allowed = {c for c in collections}
            enabled = [c["name"] for c in self.list_collections(enabled_only=True) if c["name"] in allowed]
            if not enabled:
                return []
        rows = self._candidate_chunks(terms, enabled)
        if not rows:
            return []
        # idf over candidate chunks
        n = max(1, len(rows))
        df = {t: sum(1 for r in rows if t in r["content"].lower() or t in r["name"].lower()) for t in terms}
        scored = []
        query_low = _norm(query)
        for r in rows:
            hay = (r["content"] + " " + r["name"]).lower()
            score = 0.0
            for t in terms:
                tf = hay.count(t)
                if tf:
                    score += (1.0 + min(tf, 5) * 0.2) * (1.0 + (n / (1.0 + df.get(t, 0))) * 0.05)
            if len(query_low) >= 8 and query_low in _norm(r["content"]):
                score += 3.0
            # Prefer newer version of the same document.
            if score > 0:
                scored.append((score + float(r["version"]) * 0.01, r))
        scored.sort(key=lambda x: (-x[0], x[1]["name"], x[1]["chunk_index"]))
        seen_docs = {}
        out, used = [], 0
        for score, r in scored:
            key = (r["collection"], r["name"])
            if seen_docs.get(key, 0) >= 2:
                continue
            snippet = r["content"].strip()
            if used + len(snippet) > max_chars:
                snippet = snippet[: max(0, max_chars - used)]
            if not snippet:
                break
            seen_docs[key] = seen_docs.get(key, 0) + 1
            out.append({
                "doc_id": r["doc_id"], "name": r["name"], "collection": r["collection"],
                "version": r["version"], "chunk_index": r["chunk_index"],
                "start_char": r["start_char"], "content": snippet,
                "score": round(score, 3), "sha256": r["sha256"],
                "source": f"{r['name']} (v{r['version']}, chunk {r['chunk_index'] + 1})",
            })
            used += len(snippet)
            if len(out) >= limit:
                break
        return out

    def build_context(self, query, *, limit=3, max_chars=1800, collections=None):
        """Return (context_text, sources) with explicit source labels."""
        hits = self.retrieve(query, limit=limit, max_chars=max_chars, collections=collections)
        if not hits:
            return "", []
        lines = []
        for i, h in enumerate(hits, 1):
            lines.append(f"[{i}] {h['source']} — collection: {h['collection']}\n{h['content']}")
        return "\n\n".join(lines), [{"id": i, "name": h["name"], "collection": h["collection"],
                                     "version": h["version"], "chunk": h["chunk_index"] + 1,
                                     "doc_id": h["doc_id"]}
                                    for i, h in enumerate(hits, 1)]

    def stats(self):
        with self.lock:
            return {
                "collections": self.db.execute("SELECT COUNT(*) FROM collections").fetchone()[0],
                "documents": self.db.execute("SELECT COUNT(*) FROM documents").fetchone()[0],
                "chunks": self.db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0],
                "fts5": bool(self.fts),
            }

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
