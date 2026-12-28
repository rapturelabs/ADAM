"""Lightweight conversation titles and optional AI title sanitising.

The default path is deterministic and local: no model request is made.
It removes greetings and filler, then turns the first meaningful user
message into a short title.  Callers may still request an AI-generated title
explicitly, or opt in with settings["ai_titles"].
"""
import re

FALLBACK_TITLE = "New Conversation"

# Greetings, acknowledgements and very short filler that should not become titles.
_NON_MEANINGFUL = {
    "hi", "hello", "hey", "hiya", "yo", "greetings", "howdy", "sup",
    "good morning", "good afternoon", "good evening", "good night",
    "thanks", "thank you", "thx", "cheers", "ok", "okay", "yes", "no",
    "sure", "right", "cool", "great", "nice", "bye", "goodbye",
    "how are you", "how are you doing", "what's up", "whats up",
    "hello there", "hi there", "hey there", "test", "testing",
}

_LEADING_PATTERNS = (
    r"^(?:please\s+)?(?:can|could|would|will)\s+you\s+(?:please\s+)?",
    r"^(?:please\s+)?(?:help|assist)\s+me(?:\s+to)?\s+",
    r"^(?:please\s+)?(?:i\s+need|i\s+want|i'd\s+like|i\s+would\s+like)"
    r"(?:\s+you\s+to)?\s+",
    r"^(?:please\s+)?(?:make|create|write|give|show|tell|build|generate|provide)"
    r"\s+(?:me\s+)?(?:a|an|the|some)\s+",
    r"^(?:please\s+)?(?:how\s+can\s+i|how\s+do\s+i|how\s+to|what\s+is|what's|"
    r"what\s+are|why\s+is|why\s+do|explain|describe)\s+(?:a|an|the|to)?\s*",
)

_GREETING_RE = re.compile(
    r"^(?:hi|hello|hey|hiya|yo|greetings|howdy|good\s+(?:morning|afternoon|evening|night))"
    r"(?:\s+there)?(?:\s+(?:adam|oracle))?[\s,!.:;-]*",
    re.IGNORECASE,
)

# Common words that should not be lower-cased in the middle of a title.
_SMALL_WORDS = {
    "a", "an", "and", "as", "at", "but", "by", "for", "from", "in", "into",
    "nor", "of", "on", "or", "per", "the", "to", "vs", "via", "with", "my",
    "your", "our", "is", "are", "be", "it", "its",
}

_SPECIAL_WORDS = {
    "wifi": "Wi-Fi", "wi-fi": "Wi-Fi", "wi": "Wi-Fi",
    "ai": "AI", "api": "API", "sql": "SQL", "html": "HTML", "css": "CSS",
    "url": "URL", "http": "HTTP", "https": "HTTPS", "llm": "LLM",
    "gpu": "GPU", "cpu": "CPU", "usb": "USB", "pdf": "PDF", "docx": "DOCX",
    "pptx": "PPTX", "xlsx": "XLSX", "linux": "Linux", "fedora": "Fedora",
    "mint": "Mint", "python": "Python", "javascript": "JavaScript",
    "windows": "Windows", "android": "Android", "iphone": "iPhone",
    "ios": "iOS", "chatgpt": "ChatGPT", "adam": "ADAM", "oracle": "ORACLE",
    "dns": "DNS", "ssh": "SSH", "vpn": "VPN", "ram": "RAM", "ssd": "SSD",
}


def _strip_markdown(text):
    text = re.sub(r"```.*?```", " ", text or "", flags=re.S)
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"[`*_#>~|]+", " ", text)
    return text


def _clean_text(text):
    text = _strip_markdown(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.split("\n")]
    lines = [line for line in lines if line]
    if not lines:
        return ""
    # Use the first meaningful line.  A short greeting line is skipped when a
    # real request follows on the next line.
    for line in lines:
        candidate = _remove_leading(line)
        if candidate and candidate.casefold() not in _NON_MEANINGFUL:
            return candidate
    return _remove_leading(lines[0])


def _remove_leading(text):
    clean = re.sub(r"\s+", " ", text or "").strip()
    # Remove greetings only at the start, with any following comma/colon.
    for _ in range(3):
        new = _GREETING_RE.sub("", clean, count=1).strip(" ,-:;")
        if new == clean:
            break
        clean = new
    # Remove request/politeness phrases repeatedly (e.g. "Please help me ...").
    for _ in range(5):
        changed = False
        low = clean.casefold()
        for pat in _LEADING_PATTERNS:
            match = re.match(pat, clean, flags=re.IGNORECASE)
            if match and match.end() > 0:
                clean = clean[match.end():].strip(" ,-:;")
                changed = True
                break
        if not changed:
            if low.startswith("please "):
                clean = clean[7:].strip(" ,-:;")
                changed = True
            elif low.startswith("help me "):
                clean = clean[8:].strip(" ,-:;")
                changed = True
            else:
                break
    return clean.strip(" \t\n?!.,;:\"'“”‘’()[]{}")


def _is_meaningful(text):
    low = re.sub(r"\s+", " ", (text or "").strip().casefold()).strip(" ?!.,;:")
    if not low or low in _NON_MEANINGFUL:
        return False
    tokens = [t for t in re.split(r"[^a-z0-9'-]+", low) if t]
    if not tokens:
        return False
    meaningful = [t for t in tokens if t not in _NON_MEANINGFUL and t not in {"please", "me", "my", "a", "an", "the"}]
    return bool(meaningful)


def _title_case(text):
    words = text.split()
    out = []
    n = len(words)
    for i, word in enumerate(words):
        core = word.strip("\"'“”‘’()[]{}")
        prefix = word[:len(word) - len(word.lstrip("\"'“”‘’()[]{}"))]
        suffix = word[len(word.rstrip("\"'“”‘’()[]{}")):]
        key = core.casefold()
        if key in _SPECIAL_WORDS:
            styled = _SPECIAL_WORDS[key]
        elif core and core.isupper() and len(core) >= 2:
            styled = core
        elif i not in (0, n - 1) and key in _SMALL_WORDS:
            styled = key
        else:
            # Keep internal capitals the user typed (for example "JavaScript"
            # or "ChatGPT") when they are already mixed case.
            if any(ch.isupper() for ch in core[1:]):
                styled = core[0].upper() + core[1:]
            else:
                styled = core[:1].upper() + core[1:]
        out.append(prefix + styled + suffix)
    return " ".join(out)


def _limit_title(title, max_words=7, max_chars=60):
    words = title.split()
    if len(words) > max_words:
        words = words[:max_words]
    result = " ".join(words)
    # Drop trailing small joining words left by truncation.
    while result and result.split()[-1].casefold() in _SMALL_WORDS:
        result = " ".join(result.split()[:-1])
    if len(result) > max_chars:
        cut = result[:max_chars]
        if " " in cut:
            cut = cut.rsplit(" ", 1)[0]
        result = cut.rstrip(" ,.;:-")
    return result.strip()


def _rewrite_meaning(text):
    """Turn common request forms into short noun-style titles."""
    clean = re.sub(r"\s+", " ", text).strip(" ?!.,;:")
    low = clean.casefold()
    # "fix my WiFi" / "fix the laptop connection" -> "Wi-Fi Troubleshooting"
    m = re.match(r"^(?:fix|repair|solve|troubleshoot)\s+"
                 r"(?:my\s+|the\s+|our\s+)?(.+?)(?:\s+(?:issue|problem|connection|trouble))?$",
                 clean, flags=re.IGNORECASE)
    if m:
        target = m.group(1).strip(" ?!.,;:")
        target = re.sub(r"\s+(?:is\s+)?(?:not\s+working|broken|down)$", "", target,
                        flags=re.IGNORECASE).strip()
        if target:
            if target.casefold() in ("wifi", "wi-fi", "wireless", "wireless internet"):
                word = "Wi-Fi"
            else:
                word = _rewrite_meaning(target) or _title_case(target)
            if "troubleshoot" not in low:
                return f"{word} Troubleshooting".strip()
    # "improve my nutrition" -> "Nutrition Planning"
    m = re.match(r"^(?:improve|optimize|optimise|plan|organize|organise|track|manage|start|build)\s+"
                 r"(?:my|our|the)?\s*(.+)$", clean, flags=re.IGNORECASE)
    if m:
        verb = clean.split(None, 1)[0].casefold()
        target = m.group(1).strip(" ?!.,;:")
        tlow = target.casefold()
        if tlow in ("nutrition", "diet", "eating", "meals", "meal plan", "food", "health eating"):
            return "Nutrition Planning"
        if tlow in ("wifi", "wi-fi", "internet", "connection", "network", "router"):
            return ("Wi-Fi" if tlow in ("wifi", "wi-fi") else _title_case(target)) + " Troubleshooting"
        if tlow in ("week", "weekly schedule", "my week"):
            return "Weekly Planning"
        if tlow in ("sleep",):
            return "Sleep Improvement"
        if verb in ("improve", "optimize", "optimise"):
            return f"{_title_case(target)} Improvement".strip()
        return f"{_title_case(target)} Planning".strip()
    return ""


def auto_title(text, fallback=FALLBACK_TITLE):
    """Create a concise local title from a user message without a model call.

    Returns `fallback` for greetings, filler or text with no usable meaning.
    """
    cleaned = _clean_text(text)
    if not cleaned or not _is_meaningful(cleaned):
        return fallback
    custom = _rewrite_meaning(cleaned)
    if custom:
        title = _limit_title(custom)
    else:
        # Keep the first clause/sentence when a long message has punctuation.
        first = re.split(r"(?<=[.!?])\s+|\n+", cleaned, maxsplit=1)[0]
        first = first.strip(" ?!.,;:")
        title = _limit_title(_title_case(first))
    return title or fallback


def sanitize_ai_title(raw, fallback=""):
    """Clean a model-produced title. Returns fallback when unusable."""
    if not isinstance(raw, str):
        return fallback
    text = _strip_markdown(raw)
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines()]
    line = next((line for line in lines if line), "")
    line = re.sub(r"^(?:title|conversation title)\s*:\s*", "", line, flags=re.IGNORECASE)
    line = line.strip(" \t?!.,;:\"'“”‘’`*#")
    if not line:
        return fallback
    # Use one short line/word-limited title, preserving the model's casing.
    title = _limit_title(line, max_words=8, max_chars=64)
    if not title or not _is_meaningful(title):
        return fallback
    return title


def is_placeholder_title(title):
    return not str(title or "").strip() or str(title).strip().casefold() in {
        "new conversation", "untitled chat", "untitled", "conversation",
    }
