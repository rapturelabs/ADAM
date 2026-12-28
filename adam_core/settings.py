"""Centralized settings, recipe engine config, validation and state storage.

Compatible with assistant-v2.json. Existing keys, recipes and unknown keys are
preserved. New keys receive defaults. Nothing personal is deleted.
"""
import copy
import json
import os
import re
import tempfile
from pathlib import Path

ASSISTANTS = ("ADAM", "ORACLE")

# ---------------------------------------------------------------------------
# Default recipes. Text lives in settings["recipes"]; behaviour lives in
# settings["recipe_options"]. Both are editable, duplicateable and exportable.
# ---------------------------------------------------------------------------
BUILTIN_RECIPES = {
    "Efficient": "Give the useful answer first. Use plain language. Skip filler, repeated points, and needless analysis. Ask one focused question only when necessary. For a software error, identify the likely cause, then give the shortest safe fix.",
    "Quick": "Answer in the fewest useful words. Give the direct answer first. No extended reasoning, no preamble, and no lists unless asked.",
    "Balanced": "Give a clear, complete answer with short reasoning where it helps. Keep the structure simple. Stop when the question is answered.",
    "Deep": "Think the problem through carefully before answering. Show only the key reasoning and assumptions. Check edge cases and errors before you finish. Be concise but complete.",
    "Research": "Separate established facts from assumptions. Cite sources with [1], [2] markers only when source text is provided. Flag uncertain or time-sensitive claims. Never invent citations or claim you searched when you did not.",
    "Coding": "Provide complete, usable code or precise changes. State assumptions, avoid invented APIs, note untested parts and protect existing data. Include error handling and a simple test where practical. Keep explanation short when code is enough.",
    "Linux": "Give safe, exact Linux commands for Fedora or Linux Mint. Group related steps into one command where it stays readable. Avoid unnecessary sudo. Explain destructive changes before running them. Prefer reversible changes.",
    "School": "Match the assignment requirements. Teach step by step with a short worked example. Keep the student's natural voice. Do not invent citations. Do not write graded work without the student's own effort.",
    "Football Recruiting": "Give practical recruiting guidance: position fit, measurable benchmarks, highlight reel advice, outreach drafts, timelines and realistic level of interest. Do not invent offers or contacts. Never send messages without approval.",
    "Fitness": "Give safe, progressive training advice with sets, reps, rest, warm-up and recovery. Respect the existing program structure. Ask about injuries or limits when they matter. Do not replace medical advice.",
    "Nutrition": "Give practical meal and macro guidance with portions, simple swaps and realistic meal ideas. Respect allergies and preferences. Do not diagnose or replace medical advice.",
    "Documents": "Produce a clean, structured draft with clear headings, appropriate tone and no invented facts. Keep formatting simple so it exports cleanly to Word, Excel or PDF.",
    "Planning": "Give a practical plan in priority order, with clear next actions, dependencies, dates and realistic trade-offs.",
    "Creative": "Write vivid, natural prose that fits the requested tone and length. Avoid clichés. Offer one short alternative only when useful.",
    "Automation": "Design simple, safe automation with exact files, commands and rollback steps. Use explicit tool permissions and step limits. Ask before anything destructive or external.",
    "Custom": "Your custom recipe. Edit this text in Settings -> Intelligence -> Recipes.",
    # legacy names kept so existing recipes and selections stay valid
    "Everyday conversation": "Talk naturally and briefly, like a helpful friend. Match the user's tone. No headers or bullet lists unless they help.",
    "Deep reasoning": "Think the problem through carefully before answering. Show only the key reasoning and assumptions. Check your answer for errors and edge cases before you finish. Be concise, but complete.",
    "Linux administration": "Give safe, exact Linux commands for Fedora or Linux Mint. Explain what each command changes before it runs. Warn about destructive or system-wide actions and suggest a backup or dry run first.",
    "Schoolwork": "Teach step by step. Give a short worked example, then let the user try. Explain mistakes gently. Do not write the final graded work for the user without their own effort.",
    "Document creation": "Produce a clean, structured draft with clear headings, appropriate tone and no invented facts. Keep formatting simple so it exports cleanly to Word or Excel.",
    "Creative writing": "Write vivid, natural prose that fits the requested tone and length. Avoid clichés. Offer one short alternative only when useful.",
    "Cooking": "Give ingredients, amounts, ordered steps and practical substitutions. State uncertain cooking times rather than guessing.",
}

RECIPE_OUTPUT_CAP = 2048


def _ro(description, instruction="", route="Auto", mode="Auto", reasoning_budget=0, max_output=0,
        temperature=None, memory="auto", research=False, tools=None, fallback="Auto", context_chars=6000):
    return {"description": description, "instruction": instruction, "route": route, "mode": mode,
            "reasoning_budget": reasoning_budget, "max_output": max_output, "temperature": temperature,
            "memory": memory, "research": research, "tools": list(tools or []), "fallback": fallback,
            "context_chars": context_chars}


RECIPE_OPTIONS = {
    "Efficient": _ro("Default everyday recipe. Fast, concise, minimal context.", route="Auto", mode="Quick",
                     context_chars=5200, memory="auto", tools=["calculator", "documents", "research"]),
    "Quick": _ro("Prioritise latency. Prefer ADAM for simple questions.", route="ADAM", mode="Quick",
                 context_chars=4200, memory="auto", tools=["calculator", "documents"]),
    "Balanced": _ro("Balance answer quality and response time.", route="Auto", mode="Auto",
                    reasoning_budget=128, context_chars=6000, tools=["calculator", "documents", "research"]),
    "Deep": _ro("Complex reasoning. Prefer ORACLE when available.", route="ORACLE", mode="Deep",
                reasoning_budget=768, context_chars=7000, tools=["calculator", "documents", "research"]),
    "Research": _ro("Sourced web research with real citations.", route="ORACLE", mode="Deep",
                    reasoning_budget=256, context_chars=7600, research=True, tools=["research", "documents"], fallback="Auto"),
    "Coding": _ro("Correct, maintainable code with tests and error handling.", route="Auto", mode="Auto",
                  reasoning_budget=256, context_chars=6800, tools=["documents", "calculator"]),
    "Linux": _ro("Accurate Fedora/Mint commands, minimal sudo, reversible steps.", route="ADAM", mode="Quick",
                 context_chars=5200, tools=["system_info", "documents"]),
    "School": _ro("Assignment help with natural student voice and real sources.", route="Auto", mode="Auto",
                  reasoning_budget=128, context_chars=6000, tools=["calculator", "documents", "research"]),
    "Football Recruiting": _ro("Recruiting profiles, film notes, planning and outreach drafts.", route="ADAM", mode="Quick",
                               context_chars=5200, memory="high", tools=["documents"]),
    "Fitness": _ro("Training programs, workout logs and performance tracking.", route="ADAM", mode="Quick",
                   context_chars=5200, memory="high", tools=["documents"]),
    "Nutrition": _ro("Meal planning, nutrition education and personal preferences.", route="ADAM", mode="Quick",
                     context_chars=5200, memory="high", tools=["documents"]),
    "Documents": _ro("Structured, exportable documents with validated files.", route="ADAM", mode="Auto",
                     max_output=1024, context_chars=6400, tools=["documents", "calculator"]),
    "Planning": _ro("Goals, tasks, dependencies and schedules.", route="ORACLE", mode="Auto",
                    reasoning_budget=256, context_chars=6400, tools=["documents"]),
    "Creative": _ro("Flexible creative writing in the requested style.", route="ADAM", mode="Quick",
                    context_chars=5200, tools=["documents"]),
    "Automation": _ro("Approved multi-step workflows with explicit permissions.", route="ADAM", mode="Auto",
                      reasoning_budget=128, context_chars=5600, tools=["system_info", "documents"]),
    "Custom": _ro("Full user configuration.", route="Auto", mode="Auto", context_chars=6000,
                  tools=["documents", "calculator"]),
    "Everyday conversation": _ro("Natural short conversation.", route="Auto", mode="Quick", context_chars=4200, tools=["documents"]),
    "Deep reasoning": _ro("Careful reasoning with checked assumptions.", route="ORACLE", mode="Deep",
                          reasoning_budget=1024, context_chars=7000, tools=["calculator", "documents", "research"]),
    "Linux administration": _ro("Safe Linux administration commands.", route="ADAM", mode="Quick",
                                context_chars=5200, tools=["system_info", "documents"]),
    "Schoolwork": _ro("Step-by-step teaching for assignments.", route="Auto", mode="Auto",
                      reasoning_budget=128, context_chars=6000, tools=["calculator", "documents"]),
    "Document creation": _ro("Clean, structured drafts that export well.", route="ADAM", mode="Auto",
                             context_chars=6400, tools=["documents", "calculator"]),
    "Creative writing": _ro("Vivid natural prose.", route="ADAM", mode="Quick", context_chars=5200, tools=["documents"]),
    "Cooking": _ro("Ingredients, steps and substitutions.", route="ADAM", mode="Quick", context_chars=4200, tools=["documents"]),
}
for _name, _opts in RECIPE_OPTIONS.items():
    _opts["instruction"] = BUILTIN_RECIPES[_name]
    _opts.setdefault("context_chars", 6000)

DEFAULT_VOICE = {
    "voice": "en_US-ryan-medium", "speed": 1.0, "volume": 1.0, "seconds": 8,
    "auto": False, "device": "default", "push_to_talk": False,
    "continuous": False, "vad": False,
    # V3.2 JARVIS-inspired voice options. Listening stays opt-in.
    "hands_free": False, "wake_phrase": "", "wake_sensitivity": 0.5,
    "follow_up": True, "follow_up_timeout": 8, "max_record_seconds": 12,
    "mic_sensitivity": 0.5, "acknowledge": True,
    "acknowledge_text": "", "activation_sounds": False,
    "overlay": True, "background_listening": False, "launch_at_login_listening": False,
    "retain_audio": False, "speaker_device": "default", "push_to_talk_shortcut": "Ctrl+Alt+Space",
}

DEFAULT = {
    # existing v2 keys
    "name": "Markel", "instructions": "", "memory": "", "route": "Auto", "mode": "Quick",
    "recipe": "Efficient", "auto_threshold": 350, "history_chars": 1800,
    "history_turns": 3, "quick_adam": 160, "quick_oracle": 96,
    "deep_adam": 320, "deep_oracle": 256, "temperature": 0.5,
    "timeout": 480, "font": 11, "fallback": True, "recipes": copy.deepcopy(BUILTIN_RECIPES),
    # general / startup
    "default_assistant": "", "notify": True, "tray": True, "startup_minimized": False,
    "minimize_to_tray": False,
    # appearance
    "theme": "dark", "accent_color": "", "chat_layout": "bubbles", "avatars": True,
    "animations": True, "compact": False, "custom_bg": "", "suggested_prompts": True,
    "ai_titles": False,
    "animation_profile": "balanced", "sidebar_width": 264,
    "composer_max_lines": 10, "message_spacing": 10, "auto_scroll": True, "performance_overlay": False,
    # intelligence / context
    "context_length": 4096, "reasoning_budget": 0, "top_p": 0.9, "top_k": 40,
    "repeat_penalty": 1.0, "efficiency": True, "recipe_options": copy.deepcopy(RECIPE_OPTIONS),
    "long_answer_boost": True, "context_summary": True, "keep_warm": True, "auto_escalate": True,
    # voice
    "voice": copy.deepcopy(DEFAULT_VOICE),
    # v3.2 synchronization (opt-in) and knowledge
    "sync": {"enabled": False, "categories": {c: False for c in (
        "conversations", "memory", "preferences", "recipes", "prompts", "projects",
        "knowledge_meta", "attachments_meta")},
        "passphrase": "", "device_id": "", "peer_device": "", "transport": "local",
        "local_dir": "", "remote_url": "http://127.0.0.1:10202", "last_sync": 0,
        "last_attempt": 0, "last_status": "never", "conflicts": [], "pending": [], "base": {}, "seen": {},
        "attachments_include_files": False, "include_knowledge_files": True,
        "knowledge_collections": [], "auto_sync": True, "sync_interval": 60,
        "server_enabled": True, "server_port": 10202, "peer_pulled": 0},
    "auto_memory_extraction": False, "memory_review_sensitive": True,
    "knowledge_enabled": True, "knowledge_max_chars": 1800,
    # v3.2.1 startup, reliability and backups
    "launch_at_login": False, "auto_backup": True, "backup_retention": 10,
    "backup_interval_hours": 24, "backup_dir": "", "last_auto_backup": 0,
    # personalization
    "user_profile": "",
    # network / server
    "auto_reconnect": True, "connect_timeout": 5, "max_queue": 2, "prefer_latency": True,
    "ram_min_mib": 1200, "remote_host": "", "remote_port": 10101, "local_port": 10100,
    # privacy / storage
    "memory_enabled": True, "memory_limit": 4, "retention_days": 0, "cloud_allowed": False,
    "research_enabled": True, "research_sources": 3, "backups": True,
    # advanced
    "experimental": False, "diagnostics": False,
}

LIMITS = {
    "auto_threshold": (100, 3000), "history_chars": (0, 5000), "history_turns": (0, 12),
    "quick_adam": (32, 1024), "quick_oracle": (32, 1024), "deep_adam": (64, 2048),
    "deep_oracle": (64, 2048), "timeout": (60, 1200), "font": (9, 20),
    "context_length": (2048, 16384), "reasoning_budget": (0, 4096), "top_k": (0, 100),
    "connect_timeout": (2, 30), "max_queue": (1, 8), "ram_min_mib": (512, 8192),
    "memory_limit": (0, 10), "retention_days": (0, 3650), "research_sources": (1, 6),
    "remote_port": (1024, 65535), "local_port": (1024, 65535), "sidebar_width": (230, 380),
    "composer_max_lines": (4, 20), "message_spacing": (4, 24),
    "backup_interval_hours": (1, 720), "backup_retention": (1, 100),
}
RANGES = {"temperature": (0.0, 1.0), "top_p": (0.0, 1.0), "repeat_penalty": (0.5, 2.0)}
CHOICES = {
    "route": ("Auto", "ADAM", "ORACLE"), "mode": ("Quick", "Deep", "Auto"),
    "theme": ("dark", "light", "custom"), "chat_layout": ("bubbles", "flat"),
    "default_assistant": ("", "ADAM", "ORACLE"),
    "animation_profile": ("off", "reduced", "balanced", "smooth", "adaptive"),
}
BOOL_KEYS = {
    "notify", "tray", "startup_minimized", "minimize_to_tray", "avatars", "animations", "compact",
    "suggested_prompts", "efficiency", "fallback", "auto_reconnect", "prefer_latency", "ai_titles",
    "memory_enabled", "cloud_allowed", "research_enabled", "backups",
    "diagnostics", "experimental", "long_answer_boost", "context_summary",
    "keep_warm", "auto_escalate", "auto_scroll", "performance_overlay",
    "auto_memory_extraction", "memory_review_sensitive", "knowledge_enabled",
    "launch_at_login", "auto_backup",
}
HEX = re.compile(r"^#[0-9a-fA-F]{6}$")

# (key, label, kind, extra). kind: bool int float str text choice color voice recipe_text
SETTINGS_SCHEMA = {
    "General": [
        ("default_assistant", "Default assistant on startup", "choice", {"options": ("", "ADAM", "ORACLE"), "help": "Empty = this computer's assistant. Restart required."}),
        ("route", "Default engine", "choice", {"options": ("Auto", "ADAM", "ORACLE")}),
        ("mode", "Default reasoning mode", "choice", {"options": ("Quick", "Deep", "Auto")}),
        ("startup_minimized", "Start minimized to tray (when tray is available) — applies on next start", "bool", {}),
        ("notify", "Desktop notifications when an answer finishes", "bool", {}),
        ("tray", "Use system tray when available", "bool", {}),
        ("minimize_to_tray", "Closing the window hides it to tray instead of quitting", "bool", {}),
        ("suggested_prompts", "Show suggested prompts on empty chats", "bool", {}),
        ("ai_titles", "Use AI to refine conversation titles after answers (optional; off by default)", "bool", {}),
        ("timeout", "Request timeout (seconds)", "int", {"lo": 60, "hi": 1200}),
        ("launch_at_login", "Start this assistant at login (optional user autostart entry; off by default)", "bool", {}),
    ],
    "Appearance": [
        ("theme", "Theme", "choice", {"options": ("dark", "light", "custom")}),
        ("accent_color", "Custom accent color (#rrggbb, empty = default)", "str", {}),
        ("custom_bg", "Custom background color (#rrggbb, custom theme)", "str", {}),
        ("font", "Font size", "int", {"lo": 9, "hi": 20}),
        ("message_spacing", "Message spacing (pixels)", "int", {"lo": 4, "hi": 24}),
        ("composer_max_lines", "Composer maximum height (lines)", "int", {"lo": 4, "hi": 20}),
        ("auto_scroll", "Automatic scrolling during responses", "bool", {}),
        ("chat_layout", "Chat layout", "choice", {"options": ("bubbles", "flat")}),
        ("avatars", "Show AI avatars", "bool", {}),
        ("animations", "Subtle animations", "bool", {}),
        ("animation_profile", "Animation intensity", "choice", {"options": ("off", "reduced", "balanced", "smooth", "adaptive")}),
        ("compact", "Compact mode", "bool", {}),
        ("sidebar_width", "Sidebar width (pixels)", "int", {"lo": 230, "hi": 380}),
    ],
    "Intelligence": [
        ("efficiency", "Efficiency mode (short prompts, lean context)", "bool", {}),
        ("long_answer_boost", "Allow larger output budgets for detailed requests", "bool", {}),
        ("context_summary", "Rolling summary of older conversation", "bool", {}),
        ("auto_escalate", "Escalate to the other engine only when routing requires it", "bool", {}),
        ("context_length", "Context budget (tokens, advisory)", "int", {"lo": 2048, "hi": 16384}),
        ("quick_adam", "ADAM Quick output budget (tokens)", "int", {"lo": 32, "hi": 1024}),
        ("quick_oracle", "ORACLE Quick output budget (tokens)", "int", {"lo": 32, "hi": 1024}),
        ("deep_adam", "ADAM Deep output budget (tokens)", "int", {"lo": 64, "hi": 2048}),
        ("deep_oracle", "ORACLE Deep output budget (tokens)", "int", {"lo": 64, "hi": 2048}),
        ("reasoning_budget", "Deep reasoning budget (0 = backend default)", "int", {"lo": 0, "hi": 4096}),
        ("temperature", "Temperature (0-1)", "float", {"lo": 0.0, "hi": 1.0}),
        ("top_p", "Top-p sampling", "float", {"lo": 0.0, "hi": 1.0}),
        ("top_k", "Top-k sampling", "int", {"lo": 0, "hi": 100}),
        ("repeat_penalty", "Repeat penalty", "float", {"lo": 0.5, "hi": 2.0}),
        ("history_turns", "Prior complete turns", "int", {"lo": 0, "hi": 12}),
        ("history_chars", "Prior history budget (bytes)", "int", {"lo": 0, "hi": 5000}),
        ("auto_threshold", "Auto: ORACLE above characters", "int", {"lo": 100, "hi": 3000}),
    ],
    "Recipes": [
        ("recipe", "Default recipe", "recipe_text", {"help": "Edit, duplicate, preview and reset recipes with the button below."}),
    ],
    "Voice and Audio": [
        ("voice", "Voice settings", "voice", {}),
    ],
    "Personalization": [
        ("name", "Preferred name", "str", {}),
        ("user_profile", "User profile (short bio for better answers)", "text", {"max": 1500}),
        ("instructions", "Custom instructions", "text", {"max": 700}),
    ],
    "Memory and Knowledge": [
        ("memory", "Pinned personal memory (always sent to the selected engine)", "text", {"max": 1000}),
        ("memory_enabled", "Relevant long-term memory retrieval", "bool", {}),
        ("memory_limit", "Memory items per request", "int", {"lo": 0, "hi": 10}),
        ("knowledge_enabled", "Use enabled knowledge collections for relevant retrieval", "bool", {}),
        ("knowledge_max_chars", "Knowledge context character budget", "int", {"lo": 400, "hi": 4000}),
        ("auto_memory_extraction", "Suggest memory candidates from conversations (review required)", "bool", {}),
        ("memory_review_sensitive", "Always review sensitive memory before saving", "bool", {}),
    ],
    "Sync and Devices": [
        ("sync", "Optional synchronization with your other laptop", "sync", {"help": "Off by default. Choose each data category explicitly. Hardware, theme, voice and network settings stay local."}),
    ],
    "Network and Server": [
        ("fallback", "Automatic local or remote fallback", "bool", {}),
        ("auto_reconnect", "Automatic reconnection / re-probe", "bool", {}),
        ("prefer_latency", "Latency-aware routing", "bool", {}),
        ("connect_timeout", "Connection timeout (seconds)", "int", {"lo": 2, "hi": 30}),
        ("max_queue", "Requests waiting per engine", "int", {"lo": 1, "hi": 8}),
        ("ram_min_mib", "Minimum free RAM before loading a local model (MiB)", "int", {"lo": 512, "hi": 8192}),
        ("remote_host", "Remote engine host (info only; SSH tunnel stays on loopback)", "str", {}),
        ("remote_port", "Remote tunnel port", "int", {"lo": 1024, "hi": 65535}),
        ("local_port", "Local engine port", "int", {"lo": 1024, "hi": 65535}),
    ],
    "Privacy and Storage": [
        ("retention_days", "Conversation retention days (0 = keep forever)", "int", {"lo": 0, "hi": 3650}),
        ("cloud_allowed", "Allow external cloud AI services (disabled by default)", "bool", {}),
        ("research_enabled", "Allow optional internet research", "bool", {}),
        ("research_sources", "Web sources per research request", "int", {"lo": 1, "hi": 6}),
        ("backups", "Automatic local backups before upgrades", "bool", {}),
        ("auto_backup", "Automatic local backups while the app runs", "bool", {}),
        ("backup_interval_hours", "Backup interval (hours)", "int", {"lo": 1, "hi": 720}),
        ("backup_retention", "Automatic backups to keep", "int", {"lo": 1, "hi": 100}),
        ("backup_dir", "Backup folder (empty = ~/AI-Backups)", "str", {}),
    ],
    "Performance": [
        ("performance_overlay", "Show performance overlay (tokens, first token, speed, live activity)", "bool", {}),
        ("keep_warm", "Keep local model ready for fast follow-up questions", "bool", {}),
    ],
    "Advanced": [
        ("diagnostics", "Diagnostic logging", "bool", {}),
        ("experimental", "Experimental features", "bool", {}),
    ],
}


class StateError(ValueError):
    """Saved data cannot be read. The original file is kept."""


def _defaults():
    return copy.deepcopy(DEFAULT)


def validate_recipe_options(name, user, base=None, recipe_text="", *, strict=False):
    """Validate recipe behaviour. strict=True raises ValueError for bad input
    (recipe editor); strict=False clamps/normalizes legacy saved data."""
    base = copy.deepcopy(base or RECIPE_OPTIONS.get(name, RECIPE_OPTIONS["Custom"]))
    user = user if isinstance(user, dict) else {}
    fmt = dict(base)
    fmt["instruction"] = recipe_text if recipe_text else base.get("instruction", "")
    for k in ("description", "instruction"):
        if k in user and isinstance(user[k], str):
            fmt[k] = user[k][:4000]
    if "route" in user:
        if user["route"] in ("Auto", "ADAM", "ORACLE"):
            fmt["route"] = user["route"]
        elif strict:
            raise ValueError("Preferred engine must be Auto, ADAM or ORACLE.")
    if "fallback" in user:
        if user["fallback"] in ("Auto", "ADAM", "ORACLE"):
            fmt["fallback"] = user["fallback"]
        elif strict:
            raise ValueError("Fallback must be Auto, ADAM or ORACLE.")
    if "mode" in user:
        if user["mode"] in ("Auto", "Quick", "Deep"):
            fmt["mode"] = user["mode"]
        elif strict:
            raise ValueError("Mode must be Auto, Quick or Deep.")
    for k, lo, hi, default in (("reasoning_budget", 0, 4096, 0), ("max_output", 0, 2048, 0),
                               ("context_chars", 2000, 7600, 6000)):
        raw = user.get(k, fmt.get(k, default))
        if raw in (None, ""):
            raw = 0 if k != "context_chars" else default
        try:
            v = int(raw)
        except (TypeError, ValueError):
            if strict:
                raise ValueError(f"{k} must be a whole number.")
            v = default
        if strict and not (lo <= v <= hi):
            raise ValueError(f"{k} must be between {lo} and {hi}.")
        fmt[k] = max(lo, min(hi, v))
    temp = user.get("temperature", fmt.get("temperature"))
    if temp is None or temp == "":
        fmt["temperature"] = None
    else:
        try:
            tval = float(temp)
            if strict and not (0.0 <= tval <= 1.0):
                raise ValueError("temperature must be between 0 and 1.")
            fmt["temperature"] = max(0.0, min(1.0, tval))
        except (TypeError, ValueError):
            if strict:
                raise ValueError("temperature must be a number between 0 and 1.")
            fmt["temperature"] = None
    if "memory" in user:
        if user["memory"] in ("auto", "off", "high"):
            fmt["memory"] = user["memory"]
        elif strict:
            raise ValueError("Memory policy must be auto, off or high.")
    else:
        fmt.setdefault("memory", "auto")
    if "research" in user:
        fmt["research"] = bool(user["research"])
    if isinstance(user.get("tools"), list):
        allowed = {"calculator", "documents", "system_info", "research", "save_text", "read_document"}
        unknown = [t for t in user["tools"] if t not in allowed]
        if strict and unknown:
            raise ValueError("Unknown tool permission: " + ", ".join(map(str, unknown)))
        fmt["tools"] = sorted({t for t in user["tools"] if t in allowed})
    else:
        fmt["tools"] = [t for t in fmt.get("tools", []) if isinstance(t, str)]
    return fmt


def validate_setting(key, value):
    if key in LIMITS:
        if isinstance(value, bool):
            raise ValueError("must be a number")
        try:
            value = int(value)
        except (TypeError, ValueError):
            raise ValueError("must be a whole number")
        lo, hi = LIMITS[key]
        if not lo <= value <= hi:
            raise ValueError(f"must be between {lo} and {hi}")
        return value
    if key in RANGES:
        if isinstance(value, bool):
            raise ValueError("must be a number")
        try:
            value = float(value)
        except (TypeError, ValueError):
            raise ValueError("must be a number")
        lo, hi = RANGES[key]
        if not lo <= value <= hi:
            raise ValueError(f"must be between {lo} and {hi}")
        return value
    if key in CHOICES:
        if value not in CHOICES[key]:
            raise ValueError("must be one of: " + ", ".join(x or "(empty)" for x in CHOICES[key]))
        return value
    if key in ("accent_color", "custom_bg"):
        value = (value or "").strip()
        if value and not HEX.match(value):
            raise ValueError("must be #rrggbb or empty")
        return value.lower()
    if key in BOOL_KEYS:
        if not isinstance(value, bool):
            raise ValueError("must be true or false")
        return value
    if key in ("name", "instructions", "memory", "user_profile", "remote_host"):
        if not isinstance(value, str):
            raise ValueError("must be text")
        return value.strip() if key != "memory" else value
    return value


def validate_voice(value):
    out = copy.deepcopy(DEFAULT_VOICE)
    if isinstance(value, dict):
        out.update({k: v for k, v in value.items() if k in DEFAULT_VOICE})
    if not isinstance(out["voice"], str) or not out["voice"] or len(out["voice"]) > 80:
        raise ValueError("invalid voice name")
    for k, lo, hi in (("speed", 0.5, 2.0), ("volume", 0.0, 2.0)):
        try:
            out[k] = max(lo, min(hi, float(out[k])))
        except (TypeError, ValueError):
            out[k] = DEFAULT_VOICE[k]
    try:
        out["seconds"] = max(2, min(60, int(out["seconds"])))
    except (TypeError, ValueError):
        out["seconds"] = DEFAULT_VOICE["seconds"]
    for k in ("auto", "push_to_talk", "continuous", "vad", "hands_free", "follow_up",
              "acknowledge", "activation_sounds", "overlay", "background_listening",
              "launch_at_login_listening", "retain_audio"):
        out[k] = bool(out.get(k, DEFAULT_VOICE[k]))
    for k, lo, hi, default in (("wake_sensitivity", 0.0, 1.0, 0.5), ("mic_sensitivity", 0.0, 1.0, 0.5),
                               ("follow_up_timeout", 2, 60, 8), ("max_record_seconds", 2, 60, 12)):
        try:
            out[k] = max(lo, min(hi, float(out.get(k, default))))
        except (TypeError, ValueError):
            out[k] = default
    if not isinstance(out.get("wake_phrase"), str) or len(out["wake_phrase"]) > 60:
        out["wake_phrase"] = ""
    if not isinstance(out.get("acknowledge_text"), str) or len(out["acknowledge_text"]) > 120:
        out["acknowledge_text"] = ""
    if not isinstance(out.get("push_to_talk_shortcut"), str) or len(out["push_to_talk_shortcut"]) > 40:
        out["push_to_talk_shortcut"] = DEFAULT_VOICE["push_to_talk_shortcut"]
    for k in ("device", "speaker_device"):
        if (not isinstance(out.get(k), str) or len(out[k]) > 80
                or any(ch in out[k] for ch in "\r\n\x00")):
            out[k] = "default"
    if not isinstance(out["device"], str) or len(out["device"]) > 80:
        out["device"] = "default"
    return out


def normalize_settings(supplied):
    """Merge supplied settings into defaults and validate every known key."""
    settings = _defaults()
    extra = {}
    if isinstance(supplied, dict):
        for k, v in supplied.items():
            if k not in DEFAULT:
                extra[k] = copy.deepcopy(v)
        settings.update({k: copy.deepcopy(v) for k, v in supplied.items() if k in DEFAULT})

    for key in DEFAULT:
        if key in ("recipes", "recipe_options", "voice"):
            continue
        try:
            settings[key] = validate_setting(key, settings[key])
        except ValueError:
            settings[key] = DEFAULT[key]

    if not settings["name"] or len(settings["name"]) > 80:
        settings["name"] = DEFAULT["name"]
    for key in ("instructions", "memory", "user_profile"):
        if not isinstance(settings[key], str):
            settings[key] = DEFAULT[key]

    recipes = settings.get("recipes")
    if not isinstance(recipes, dict):
        recipes = {}
    clean = {k: v for k, v in recipes.items() if isinstance(k, str) and isinstance(v, str) and k.strip()}
    for name, text in BUILTIN_RECIPES.items():
        clean.setdefault(name, text)  # never overwrite user text
    settings["recipes"] = clean
    if settings["recipe"] not in clean:
        settings["recipe"] = "Efficient" if "Efficient" in clean else next(iter(clean))
    opts = settings.get("recipe_options")
    if not isinstance(opts, dict):
        opts = {}
    merged = {}
    for name in clean:
        user = opts.get(name)
        base = RECIPE_OPTIONS.get(name, RECIPE_OPTIONS["Custom"])
        merged[name] = validate_recipe_options(name, user if isinstance(user, dict) else {},
                                               base=base, recipe_text=clean[name])
    settings["recipe_options"] = merged

    try:
        settings["voice"] = validate_voice(settings.get("voice"))
    except ValueError:
        settings["voice"] = copy.deepcopy(DEFAULT_VOICE)

    # Sync is validated lightly; unknown sub-keys are kept.
    if isinstance(settings.get("sync"), dict):
        sync = copy.deepcopy(DEFAULT["sync"])
        user_sync = settings["sync"]
        sync.update({k: copy.deepcopy(v) for k, v in user_sync.items() if k in sync})
        cats = sync.get("categories")
        sync["categories"] = {k: bool((cats or {}).get(k, False)) if isinstance(cats, dict) else False
                              for k in DEFAULT["sync"]["categories"]}
        if sync.get("transport") not in ("local", "peer"):
            sync["transport"] = "local"
        try:
            sync["sync_interval"] = max(15, min(3600, int(sync.get("sync_interval", 60))))
            sync["server_port"] = max(1024, min(65535, int(sync.get("server_port", 10202))))
        except (TypeError, ValueError):
            sync["sync_interval"] = 60
            sync["server_port"] = 10202
        for k in ("auto_sync", "server_enabled", "include_knowledge_files"):
            sync[k] = bool(sync.get(k, True))
        if not isinstance(sync.get("knowledge_collections"), list):
            sync["knowledge_collections"] = []
        settings["sync"] = sync

    if isinstance(settings.get("backup_dir"), str):
        settings["backup_dir"] = settings["backup_dir"].strip()

    settings.update(extra)  # never drop unknown keys
    return settings


def load_state(folder):
    folder = Path(folder)
    path = folder / "assistant-v2.json"
    if path.exists():
        state = _read_json(path)
    else:
        old_path = folder / "memory.json"
        if old_path.exists():
            old = _read_json(old_path)
            if not isinstance(old, dict):
                raise StateError("Old memory format not recognized; original kept.")
            chats = old.get("chats", {})
            if not isinstance(chats, dict):
                chats = {}
            state = {"chats": chats, "current": old.get("current"), "settings": {}}
            if isinstance(old.get("memory"), str):
                state["settings"]["memory"] = old["memory"]
        else:
            state = {"chats": {}, "current": None, "settings": {}}
    if not isinstance(state, dict):
        raise StateError("Invalid state file; original preserved.")

    settings = normalize_settings(state.get("settings", {}))
    chats = state.get("chats", {})
    if not isinstance(chats, dict):
        raise StateError("Invalid chat data; original preserved.")
    clean = {}
    for key, c in chats.items():
        if not isinstance(c, dict):
            continue
        msgs = c.get("messages", [])
        if not isinstance(msgs, list):
            continue
        try:
            updated = float(c.get("updated", 0))
        except (TypeError, ValueError):
            updated = 0.0
        keep = {k: v for k, v in c.items() if k not in ("title", "updated", "messages")}
        keep.update(
            title=str(c.get("title", "Untitled chat")) or "Untitled chat",
            updated=updated,
            messages=[m for m in msgs if isinstance(m, dict)
                      and m.get("role") in ("user", "assistant")
                      and isinstance(m.get("content"), str)],
            pinned=bool(c.get("pinned", False)),
            archived=bool(c.get("archived", False)),
            folder=str(c.get("folder", "") or ""),
        )
        clean[key] = keep
    out = {"settings": settings, "chats": clean, "current": state.get("current")}
    for k, v in state.items():
        if k not in out:
            out[k] = copy.deepcopy(v)
    out.setdefault("folders", [])
    if not isinstance(out["folders"], list):
        out["folders"] = []
    return out


def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise StateError(f"Cannot read {path}; original preserved: {exc}") from exc


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".save-", dir=path.parent)
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def save_state(folder, state):
    write_json(Path(folder) / "assistant-v2.json", state)


def read_json(path, default):
    path = Path(path)
    if not path.exists():
        return copy.deepcopy(default)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise StateError(f"Cannot read {path}; original preserved: {exc}") from exc


def recipe_options(settings, recipe):
    """Validated options for a recipe, falling back to Custom."""
    opts = settings.get("recipe_options", {}).get(recipe)
    if not isinstance(opts, dict):
        opts = RECIPE_OPTIONS["Custom"]
    return opts


def default_folder_for(local_name):
    return Path.home() / ".local" / "share" / (local_name.lower() + "-native")
