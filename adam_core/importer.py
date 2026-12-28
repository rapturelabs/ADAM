"""Local import/migration for future ChatGPT transfers.

Supports ChatGPT export JSON/ZIP archives, generic JSON conversations, Markdown,
plain text, PDF, Word, Excel and CSV. Nothing here contacts the network.
Imports are previewed, selectable, duplicate-checked, given stable IDs and
provenance, and can be rolled back. Memory summaries are only imported after
the user explicitly selects them.
"""
import copy
import hashlib
import json
import re
import shutil
import time
import uuid
import zipfile
from pathlib import Path

import assistant_tools as AT
from . import settings as S

MAX_IMPORT_BYTES = 200 * 1024 * 1024
MAX_MESSAGES_PER_CHAT = 500
MAX_MESSAGE_CHARS = 100_000
CONVERSATION_EXT = {".json", ".zip"}
DOCUMENT_EXT = {".pdf", ".docx", ".odt", ".xlsx", ".csv", ".txt", ".md", ".pptx"}
ALLOWED_EXT = CONVERSATION_EXT | DOCUMENT_EXT


class ImportFormatError(ValueError):
    pass


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _clean_text(value, limit=MAX_MESSAGE_CHARS):
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or ""))
        value = "\n".join(parts)
    elif isinstance(value, dict):
        value = value.get("text") or value.get("content") or ""
    value = str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    return value[:limit]


def _normalize_messages(raw_messages):
    out = []
    if not isinstance(raw_messages, list):
        return out
    for m in raw_messages[:MAX_MESSAGES_PER_CHAT]:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or m.get("author") or "").lower()
        if role in ("human", "me"):
            role = "user"
        if role in ("ai", "bot", "adam", "oracle", "assistant"):
            role = "assistant"
        if role not in ("user", "assistant"):
            continue
        content = m.get("content")
        if isinstance(content, dict):
            content = content.get("parts", content.get("text", ""))
        content = _clean_text(content)
        if not content:
            continue
        entry = {"role": role, "content": content}
        if m.get("engine") in ("ADAM", "ORACLE"):
            entry["engine"] = m["engine"]
        out.append(entry)
    return out


def _chatgpt_mapping_messages(conv):
    mapping = conv.get("mapping")
    if not isinstance(mapping, dict) or not mapping:
        return []
    leaves = [n for n in mapping.values() if isinstance(n, dict) and not n.get("children")]
    current = conv.get("current_node") if conv.get("current_node") in mapping else (
        leaves[0].get("id") if leaves and leaves[0].get("id") in mapping else None)
    if current is None:
        # Pick the deepest node.
        best, depth_best = None, -1
        for node in mapping.values():
            if not isinstance(node, dict):
                continue
            depth, cur, seen = 0, node, set()
            while isinstance(cur, dict) and cur.get("parent") in mapping and cur.get("parent") not in seen:
                seen.add(cur.get("parent"))
                cur = mapping[cur.get("parent")]
                depth += 1
            if depth > depth_best:
                best, depth_best = node, depth
        if best is None:
            return []
        current = best.get("id")
    chain = []
    seen = set()
    while current in mapping and current not in seen:
        seen.add(current)
        node = mapping[current]
        if not isinstance(node, dict):
            break
        msg = node.get("message")
        if isinstance(msg, dict):
            chain.append(msg)
        current = node.get("parent")
    chain.reverse()
    messages = []
    for msg in chain[:MAX_MESSAGES_PER_CHAT]:
        author = msg.get("author") if isinstance(msg.get("author"), dict) else {}
        role = str(author.get("role") or "").lower()
        if role not in ("user", "assistant"):
            continue
        content_obj = msg.get("content") if isinstance(msg.get("content"), dict) else {}
        ctype = content_obj.get("content_type", "text")
        if ctype not in ("text", "multimodal_text"):
            continue
        text = _clean_text(content_obj.get("parts", content_obj.get("text", "")))
        if text:
            messages.append({"role": role, "content": text})
    return messages


def _extract_memory_candidates(data):
    cands = []
    def add(value):
        if isinstance(value, str):
            for line in value.splitlines():
                line = " ".join(line.strip(" -•*\t").split())
                if len(line) >= 3:
                    cands.append(line[:500])
        elif isinstance(value, list):
            for v in value:
                add(v)
        elif isinstance(value, dict):
            for k in ("facts", "memory", "memories", "summary", "items", "content", "text"):
                if k in value:
                    add(value[k])
    if isinstance(data, dict):
        for key in ("memories", "memory", "user_memory", "memory_summary", "facts", "memory_summary_text"):
            if key in data:
                add(data[key])
    seen, out = set(), []
    for c in cands:
        low = c.casefold()
        if low not in seen:
            seen.add(low)
            out.append(c)
    return out[:200]


def _extract_preferences(data):
    """Find ChatGPT preference-like strings without importing them automatically."""
    cands = []
    def add(value, key="preference"):
        if isinstance(value, str):
            text = " ".join(value.split()).strip()
            if 2 <= len(text) <= 500:
                cands.append({"text": text, "source_key": key})
        elif isinstance(value, list):
            for v in value:
                add(v, key)
        elif isinstance(value, dict):
            for k in ("custom_instructions", "instructions", "preferences", "traits",
                      "response_preferences", "about_user"):
                if k in value:
                    add(value[k], k)
    if isinstance(data, dict):
        for key in ("custom_instructions", "instructions", "preferences", "user_preferences",
                    "traits", "response_preferences", "user_profile"):
            if key in data:
                add(data[key], key)
    seen, out = set(), []
    for c in cands:
        low = c["text"].casefold()
        if low not in seen:
            seen.add(low)
            out.append(c)
    return out[:100]


def _knowledge_candidates_from_archive(z, names, read_member):
    """Readable text/Markdown/CSV files in an archive as optional knowledge imports."""
    out = []
    for name in names:
        if name.endswith("/") or "__MACOSX" in name or "/" in name.strip("/") and name.count("/") > 2:
            continue
        ext = Path(name).suffix.lower()
        if ext not in (".md", ".txt", ".csv"):
            continue
        try:
            info = z.getinfo(name)
            if info.file_size > 2 * 1024 * 1024:
                continue
            text = read_member(name).decode("utf-8-sig", errors="replace").strip()
            if text:
                out.append({"name": Path(name).name, "text": text[:MAX_MESSAGE_CHARS],
                            "source_member": name})
        except Exception:
            continue
    return out[:100]


def _conversations_from_json(data):
    """Return (conversations, memory_candidates, warnings)."""
    warnings = []
    mem = _extract_memory_candidates(data)
    convs = []
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and ("mapping" in item or "messages" in item):
                convs.append(item)
        if not convs:
            raise ImportFormatError("JSON list does not contain conversations.")
    elif isinstance(data, dict):
        if "mapping" in data or "messages" in data:
            convs.append(data)
        elif isinstance(data.get("conversations"), list):
            convs = [c for c in data["conversations"] if isinstance(c, dict)]
        elif isinstance(data.get("chats"), dict):
            for key, c in data["chats"].items():
                if isinstance(c, dict):
                    c = dict(c)
                    c.setdefault("title", c.get("title") or "Imported chat")
                    c.setdefault("id", key)
                    convs.append(c)
        elif isinstance(data.get("chats"), list):
            convs = [c for c in data["chats"] if isinstance(c, dict)]
    if not convs:
        raise ImportFormatError("No conversations found in this JSON file. Check the export format.")
    out = []
    for conv in convs:
        if "mapping" in conv:
            messages = _chatgpt_mapping_messages(conv)
        else:
            messages = _normalize_messages(conv.get("messages"))
        if not messages:
            warnings.append(f"Skipped a conversation with no readable user/assistant messages: {conv.get('title', '')[:40]}")
            continue
        title = _clean_text(conv.get("title") or (messages[0]["content"][:60]), 120) or "Imported conversation"
        created = conv.get("create_time") or conv.get("created") or conv.get("updated") or 0
        try:
            created = float(created)
        except (TypeError, ValueError):
            created = 0.0
        out.append({"title": title, "messages": messages, "created": created, "update_time": conv.get("update_time")})
    return out, mem, warnings


def _parse_markdown_conversation(text, title):
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    pattern = re.compile(r"^\s*#{1,4}\s+(user|human|assistant|adam|oracle|ai)\s*:?\s*$", re.I)
    messages, current_role, buf = [], None, []
    def flush():
        if current_role and "\n".join(buf).strip():
            messages.append({"role": current_role, "content": "\n".join(buf).strip()[:MAX_MESSAGE_CHARS]})
    for line in lines:
        m = pattern.match(line)
        if m:
            flush()
            who = m.group(1).lower()
            current_role = "user" if who in ("user", "human") else "assistant"
            buf = []
        else:
            buf.append(line)
    flush()
    if not messages:
        body = text.strip()
        if body:
            messages = [{"role": "user", "content": body[:MAX_MESSAGE_CHARS]}]
    return messages


def _preview_archive(path, file_hash):
    items, mem, warnings, prefs, knowledge = [], [], [], [], []
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            info_map = {i.filename: i for i in z.infolist()}
            def read_member(name):
                info = info_map[name]
                if info.file_size > 80 * 1024 * 1024:
                    raise ImportFormatError(f"Archive member too large: {name}")
                with z.open(info) as f:
                    return f.read(80 * 1024 * 1024 + 1)
            conv_members = [n for n in names if re.fullmatch(r"(?:conversations|chat|chats)\.json", n.rsplit("/", 1)[-1], re.I)]
            # Preferences and knowledge are extracted from dedicated archive members.
            for name in names:
                base = name.rsplit("/", 1)[-1].lower()
                if not base.endswith(".json"):
                    continue
                try:
                    if base in ("user.json", "profile.json", "preferences.json"):
                        pdata = json.loads(read_member(name).decode("utf-8-sig", errors="replace"))
                        prefs.extend(_extract_preferences(pdata))
                        mem.extend(_extract_memory_candidates(pdata))
                    elif base in ("conversations.json", "chat.json", "chats.json"):
                        cdata = json.loads(read_member(name).decode("utf-8-sig", errors="replace"))
                        prefs.extend(_extract_preferences(cdata))
                except Exception:
                    pass
            knowledge = _knowledge_candidates_from_archive(z, names, read_member)
            if not conv_members:
                conv_members = [n for n in names if n.lower().endswith(".json") and "user" not in n.lower() and "message_feedback" not in n]
            for name in conv_members[:5]:
                try:
                    data = json.loads(read_member(name).decode("utf-8-sig", errors="replace"))
                    convs, m, w = _conversations_from_json(data)
                    mem.extend(m)
                    warnings.extend(w)
                    for conv in convs:
                        items.append({"kind": "conversation", "title": conv["title"],
                                      "messages": conv["messages"], "created": conv["created"],
                                      "_member": name})
                except Exception as exc:
                    warnings.append(f"Could not read {name}: {exc}")
            # Memory summaries in separate archive files (for example memory.json)
            for name in [n for n in names if re.fullmatch(r"memory(?:[_-].*)?\.json", n.rsplit("/", 1)[-1], re.I)][:3]:
                try:
                    mem_data = json.loads(read_member(name).decode("utf-8-sig", errors="replace"))
                    mem.extend(_extract_memory_candidates(mem_data))
                except Exception:
                    pass
            if not items:
                # ZIP without JSON conversations: treat readable docs as document items
                for name in names:
                    if name.endswith("/") or "__MACOSX" in name:
                        continue
                    ext = Path(name).suffix.lower()
                    if ext in (".md", ".txt", ".csv", ".json"):
                        try:
                            text = read_member(name).decode("utf-8-sig", errors="replace").strip()
                            if text:
                                items.append({"kind": "document", "title": Path(name).name,
                                              "text": text[:MAX_MESSAGE_CHARS], "_member": name})
                        except Exception:
                            pass
    except zipfile.BadZipFile as exc:
        raise ImportFormatError("Invalid ZIP archive.") from exc
    if not items and not knowledge and not mem and not prefs:
        raise ImportFormatError("No conversations or documents found in this archive.")
    return items, mem, warnings, prefs, knowledge


def preview_import(path, *, existing_chats=None, existing_docs=None, existing_prefs=None):
    """Inspect a file/archive without changing any data.

    Returns a preview dict with selectable items (full content included for the
    local import dialog; not sent anywhere), memory candidates and warnings.
    """
    p = Path(path).expanduser()
    if not p.is_file():
        raise ImportFormatError("Choose an existing file.")
    if p.stat().st_size > MAX_IMPORT_BYTES:
        raise ImportFormatError("File is larger than the 200 MB import limit.")
    ext = p.suffix.lower()
    if ext not in ALLOWED_EXT:
        raise ImportFormatError("Unsupported import format. Supported: ChatGPT JSON/ZIP, JSON, Markdown, TXT, PDF, DOCX, ODT, XLSX, CSV, PPTX.")
    file_hash = _sha256_file(p)
    items, mem, warnings = [], [], []
    pref_candidates, knowledge_candidates = [], []
    if ext == ".zip":
        items, mem, warnings, pref_candidates, knowledge_candidates = _preview_archive(p, file_hash)
    elif ext == ".json":
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except (ValueError, OSError) as exc:
            raise ImportFormatError(f"Invalid JSON file: {exc}") from exc
        mem = _extract_memory_candidates(data)
        pref_candidates = _extract_preferences(data)
        try:
            convs, m2, warnings = _conversations_from_json(data)
            mem.extend(m2)
            for conv in convs:
                items.append({"kind": "conversation", "title": conv["title"], "messages": conv["messages"],
                              "created": conv["created"]})
        except ImportFormatError:
            if mem:
                warnings.append("This JSON contains memory summaries but no conversations.")
            else:
                raise
    elif ext in (".md", ".txt"):
        text = p.read_text(encoding="utf-8-sig", errors="replace")
        title = p.stem.replace("_", " ").replace("-", " ").strip()[:80] or "Imported note"
        m = re.search(r"^\s*#\s+(.+)$", text, re.M)
        if m:
            title = m.group(1).strip()[:80]
        messages = _parse_markdown_conversation(text, title)
        items.append({"kind": "conversation", "title": title, "messages": messages, "created": p.stat().st_mtime})
    else:
        try:
            text = AT.text_read(p)
        except Exception as exc:
            raise ImportFormatError(str(exc)) from exc
        if not text.strip():
            raise ImportFormatError("No readable text found in this file.")
        items.append({"kind": "document", "title": p.name, "text": text, "created": p.stat().st_mtime})

    # stable identifiers + duplicate detection
    existing_hashes = set()
    for c in (existing_chats or {}).values():
        src = c.get("import_source") if isinstance(c, dict) else None
        if isinstance(src, dict) and src.get("hash"):
            existing_hashes.add(str(src["hash"]) + ":" + str(src.get("item_index", "")))
        if isinstance(src, dict) and src.get("item_hash"):
            existing_hashes.add(str(src["item_hash"]))
    existing_docs = set(existing_docs or [])
    for idx, item in enumerate(items):
        item.setdefault("created", 0)
        item["_index"] = idx
        digest_src = item["title"] + "\n" + (
            "\n".join(m["role"] + ":" + m["content"] for m in item["messages"])
            if item["kind"] == "conversation" else item.get("text", ""))
        item_hash = hashlib.sha256(digest_src.encode("utf-8", errors="replace")).hexdigest()
        item["id"] = "imp-" + hashlib.sha1((file_hash + str(idx)).encode()).hexdigest()[:14]
        item["item_hash"] = item_hash
        item["source"] = {"path": str(p), "name": p.name, "format": ext.lstrip("."), "hash": file_hash, "item_index": idx}
        if item["kind"] == "conversation":
            item["duplicate"] = item_hash in existing_hashes
            item["message_count"] = len(item["messages"])
            item["preview"] = (item["messages"][0]["content"][:160] + " …" if item["messages"] else "")[:200]
        else:
            item["duplicate"] = item["title"] in existing_docs
            item["preview"] = item["text"][:200]
            item["chars"] = len(item["text"])
    # de-duplicate memory candidates
    seen, mc = set(), []
    for c in mem:
        low = c.casefold().strip()
        if low and low not in seen:
            seen.add(low)
            mc.append(c)
    # de-duplicate preference candidates and flag existing ones
    existing_pref_set = {str(x).casefold().strip() for x in (existing_prefs or [])}
    seen_p = set()
    pcs = []
    for pc in pref_candidates:
        text = pc.get("text", "") if isinstance(pc, dict) else str(pc)
        low = text.casefold().strip()
        if text and low not in seen_p:
            seen_p.add(low)
            pcs.append({"text": text,
                        "source_key": pc.get("source_key", "preference") if isinstance(pc, dict) else "preference",
                        "duplicate": low in existing_pref_set})
    kcs = []
    for kc in knowledge_candidates:
        kcs.append({**kc, "duplicate": kc.get("name") in existing_docs})
    return {"source_path": str(p), "format": ext.lstrip("."), "hash": file_hash,
            "preview_id": uuid.uuid4().hex[:12], "items": items,
            "memory_candidates": mc, "warnings": warnings,
            "preference_candidates": pcs, "knowledge_candidates": kcs,
            "total_items": len(items), "duplicate_items": sum(1 for i in items if i.get("duplicate"))}


def _batches_path(folder):
    return Path(folder) / "imports" / "batches.json"


def load_batches(folder):
    p = _batches_path(folder)
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _save_batches(folder, batches):
    p = _batches_path(folder)
    p.parent.mkdir(parents=True, exist_ok=True)
    S.write_json(p, batches)


def import_selection(folder, state, memory, preview, selected_ids, *, memory_indices=None,
                     project="", batch_id=None, now=None, preference_indices=None,
                     knowledge_indices=None, knowledge_store=None, knowledge_collection="General Knowledge",
                     progress=None):
    """Import selected preview items and approved memory candidates.

    The original file is copied into folder/imports/<batch>/ before parsing.
    Existing chats and memories are never overwritten. Returns a summary dict.
    """
    folder = Path(folder)
    batch_id = batch_id or ("imp-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4])
    now = float(now or time.time())
    selected = {str(i) for i in (selected_ids or [])}
    chosen = [it for it in preview.get("items", []) if it["id"] in selected]
    chosen_mem = []
    for idx in (memory_indices or []):
        try:
            chosen_mem.append(preview.get("memory_candidates", [])[int(idx)])
        except (ValueError, IndexError):
            pass
    chosen_prefs = []
    for idx in (preference_indices or []):
        try:
            pc = preview.get("preference_candidates", [])[int(idx)]
            if not pc.get("duplicate"):
                chosen_prefs.append(pc)
        except (ValueError, IndexError):
            pass
    chosen_knowledge = []
    for idx in (knowledge_indices or []):
        try:
            kc = preview.get("knowledge_candidates", [])[int(idx)]
            if not kc.get("duplicate"):
                chosen_knowledge.append(kc)
        except (ValueError, IndexError):
            pass
    duplicate_count = sum(1 for it in chosen if it.get("duplicate"))
    if (not any(not it.get("duplicate") for it in chosen) and not chosen_mem
            and not chosen_prefs and not chosen_knowledge):
        # Nothing new to import: do not copy the source or record an empty batch.
        return {"batch_id": None, "imported_chats": [], "imported_count": 0,
                "duplicates": duplicate_count, "added_facts": [], "added_documents": [],
                "original_copy": None, "warnings": ["All selected items already exist."] if duplicate_count else []}
    def report(message):
        if progress:
            try:
                progress(message)
            except Exception:
                pass
        return message

    report(f"Preparing import batch {batch_id}")
    source_path = Path(preview.get("source_path", ""))
    preserved = None
    if source_path.is_file():
        import os
        dest_dir = folder / "imports" / batch_id
        dest_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(dest_dir, 0o700)
        except OSError:
            pass
        safe_name = re.sub(r"[^A-Za-z0-9._ -]", "_", source_path.name)[:120] or "import.bin"
        dest = dest_dir / safe_name
        shutil.copy2(source_path, dest)
        try:
            os.chmod(dest, 0o600)
        except OSError:
            pass
        preserved = str(dest)

    chats = state.setdefault("chats", {})
    folders = state.setdefault("folders", [])
    imported_chats, duplicates, added_facts, added_docs, warnings = [], 0, [], [], []
    memory_hash = preview.get("hash", "")
    total_work = len(chosen) + len(chosen_mem) + len(chosen_prefs) + len(chosen_knowledge)
    done_work = 0

    def tick(label):
        nonlocal done_work
        done_work += 1
        if total_work:
            report(f"{label} ({done_work}/{total_work})")

    for item in chosen:
        if item.get("duplicate"):
            duplicates += 1
            tick(f"Skipped duplicate: {item.get('title', '')[:40]}")
            continue
        src = item.get("source", {})
        if item["kind"] == "conversation":
            cid = item["id"]
            if cid in chats:
                cid = cid + "-" + uuid.uuid4().hex[:4]
            title = item.get("title") or "Imported conversation"
            chat = {"title": title, "messages": copy.deepcopy(item["messages"]),
                    "updated": float(item.get("created") or now) or now,
                    "pinned": False, "archived": False, "folder": project or "",
                    "import_source": {**src, "item_hash": item.get("item_hash", "")},
                    "import_batch": batch_id, "import_id": item["id"]}
            chats[cid] = chat
            imported_chats.append(cid)
            tick(f"Imported conversation: {title[:40]}")
            if project and project not in folders:
                folders.append(project)
            try:
                memory.index_conversation(cid, title, chat["messages"], chat["updated"],
                                          project or "", False, False)
            except Exception as exc:
                warnings.append(f"Index warning for {title}: {exc}")
        else:
            name = item["title"]
            existing = {d["name"] for d in memory.list_documents()}
            if name in existing:
                name = f"{name} [{batch_id[-6:]}]"
            try:
                memory.index_document(name, item.get("text", ""))
                added_docs.append(name)
                tick(f"Imported document: {name[:40]}")
            except Exception as exc:
                warnings.append(f"Could not index {item['title']}: {exc}")
                tick(f"Document warning: {item['title'][:40]}")
    for fact in chosen_mem:
        try:
            fid, status = memory.add_fact(fact, project=project or "Imported",
                                          source=f"import:{batch_id}")
            if status == "added":
                added_facts.append(fid)
            tick("Imported memory candidate (unconfirmed)")
        except Exception as exc:
            warnings.append(f"Memory warning: {exc}")
            tick("Memory warning")
    added_prefs = []
    added_pref_records = []
    for pc in chosen_prefs:
        rec = {"text": pc.get("text", ""), "source": pc.get("source_key", "preference"),
               "provenance": {**preview.get("source", {}), "path": preview.get("source_path"),
                              "format": preview.get("format"), "hash": preview.get("hash", "")},
               "batch_id": batch_id, "confirmed": False}
        try:
            rid = memory.add_record(rec["text"], "preferences", origin=f"import:{batch_id}:pref",
                                    source=f"import:{batch_id}", confirmed=False)
            rec["record_id"] = rid
            added_pref_records.append(rid)
        except Exception as exc:
            warnings.append(f"Preference warning: {exc}")
        state.setdefault("imported_preferences", []).append(rec)
        added_prefs.append(rec["text"])
        tick("Imported preference candidate (unconfirmed)")
    added_knowledge = []
    if knowledge_store is not None:
        for kc in chosen_knowledge:
            try:
                import tempfile as _tf
                with _tf.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as tf:
                    tf.write(kc.get("text", ""))
                    tmp_path = tf.name
                try:
                    res = knowledge_store.ingest_file(tmp_path, knowledge_collection,
                                                      name=kc.get("name", "imported.md"))
                    if res.get("status") in ("added", "new_version"):
                        added_knowledge.append(res["doc_id"])
                finally:
                    try:
                        Path(tmp_path).unlink(missing_ok=True)
                    except OSError:
                        pass
                tick(f"Imported knowledge: {kc.get('name', '')[:40]}")
            except Exception as exc:
                warnings.append(f"Knowledge warning: {exc}")
                tick("Knowledge warning")
    report("Saving import state")
    S.save_state(folder, state)
    batch = {"batch_id": batch_id, "time": now, "source": preview.get("source_path"),
             "format": preview.get("format"), "hash": memory_hash,
             "original_copy": preserved, "imported_chats": imported_chats,
             "duplicates": duplicates, "added_facts": added_facts, "added_documents": added_docs,
             "added_preferences": added_prefs, "added_preference_records": added_pref_records,
             "added_knowledge": added_knowledge,
             "memory_items": chosen_mem, "project": project}
    batches = load_batches(folder)
    batches.append(batch)
    _save_batches(folder, batches)
    report("Import finished")
    return {"batch_id": batch_id, "imported_chats": imported_chats,
            "imported_count": len(imported_chats), "duplicates": duplicates,
            "added_facts": added_facts, "added_documents": added_docs,
            "added_preferences": added_prefs, "added_preference_records": added_pref_records,
            "added_knowledge": added_knowledge,
            "original_copy": preserved, "warnings": warnings}


def rollback_import(folder, state, memory, batch_id, knowledge_store=None):
    """Remove everything created by one import batch. Original copy stays."""
    batches = load_batches(folder)
    record = next((b for b in batches if b.get("batch_id") == batch_id), None)
    if record is None:
        raise ValueError("Import batch not found.")
    chats = state.get("chats", {})
    removed_chats = 0
    for cid in list(record.get("imported_chats", [])):
        if cid in chats and chats[cid].get("import_batch") == batch_id:
            del chats[cid]
            removed_chats += 1
            if state.get("current") == cid:
                state["current"] = None
            try:
                memory.delete_conversation(cid)
            except Exception:
                pass
    removed_facts = 0
    for fid in record.get("added_facts", []):
        try:
            row = next((f for f in memory.list_facts() if f["id"] == fid), None)
            if row and str(row.get("source", "")).startswith("import:"):
                memory.delete_fact(fid)
                removed_facts += 1
            elif isinstance(fid, str):
                rec = memory.get_record(fid, include_deleted=True)
                if rec and str(rec.get("origin", "")).startswith("import"):
                    memory.delete_record(fid)
                    removed_facts += 1
        except Exception:
            pass
    for rid in record.get("added_preference_records", []):
        try:
            rec = memory.get_record(rid, include_deleted=True)
            if rec and str(rec.get("origin", "")).startswith("import"):
                memory.delete_record(rid)
        except Exception:
            pass
    removed_docs = 0
    for name in record.get("added_documents", []):
        try:
            memory.delete_document(name)
            removed_docs += 1
        except Exception:
            pass
    prefs = state.get("imported_preferences") or []
    removed_prefs = sum(1 for p in prefs if isinstance(p, dict) and p.get("batch_id") == batch_id)
    if removed_prefs:
        state["imported_preferences"] = [p for p in prefs
                                         if not (isinstance(p, dict) and p.get("batch_id") == batch_id)]
    removed_knowledge = 0
    if knowledge_store is not None:
        for doc_id in record.get("added_knowledge", []):
            if knowledge_store.delete_document(doc_id):
                removed_knowledge += 1
    batches = [b for b in batches if b.get("batch_id") != batch_id]
    _save_batches(folder, batches)
    S.save_state(folder, state)
    return {"batch_id": batch_id, "removed_chats": removed_chats,
            "removed_facts": removed_facts, "removed_documents": removed_docs,
            "removed_preferences": removed_prefs, "removed_knowledge": removed_knowledge}
