"""Markdown parser, lightweight syntax highlighter and Tk Text renderer."""
import re

# --------------------------------------------------------------------- parsing
FENCE = re.compile(r"^\s*```\s*([\w+#.-]*)\s*$")
HEADING = re.compile(r"^\s*(#{1,6})\s+(.*?)\s*#*\s*$")
HR = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
LIST = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$")
TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")
QUOTE = re.compile(r"^\s*>\s?(.*)$")


def _split_table_row(line):
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def parse_blocks(text):
    """Turn markdown into a list of block dicts. Tolerant of partial streams."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    blocks = []
    i = 0
    para = []

    def flush_para():
        if para:
            joined = "\n".join(para).strip()
            if joined:
                blocks.append({"type": "paragraph", "text": joined})
            para.clear()

    while i < len(lines):
        line = lines[i]
        m = FENCE.match(line)
        if m:
            flush_para()
            lang = (m.group(1) or "").lower()
            code = []
            i += 1
            while i < len(lines) and not FENCE.match(lines[i]):
                code.append(lines[i])
                i += 1
            i += 1  # skip closing fence (or end of partial stream)
            blocks.append({"type": "code", "lang": lang, "code": "\n".join(code)})
            continue
        hm = HEADING.match(line)
        if hm:
            flush_para()
            blocks.append({"type": "heading", "level": min(6, len(hm.group(1))), "text": hm.group(2)})
            i += 1
            continue
        if HR.match(line):
            flush_para()
            blocks.append({"type": "hr"})
            i += 1
            continue
        qm = QUOTE.match(line)
        if qm:
            flush_para()
            quoted = []
            while i < len(lines) and QUOTE.match(lines[i]):
                quoted.append(QUOTE.match(lines[i]).group(1))
                i += 1
            blocks.append({"type": "quote", "text": "\n".join(quoted)})
            continue
        lm = LIST.match(line)
        if lm:
            flush_para()
            indent = len(lm.group(1).expandtabs(4))
            marker = lm.group(2)
            items = []
            while i < len(lines):
                lm2 = LIST.match(lines[i])
                if not lm2:
                    break
                ind = len(lm2.group(1).expandtabs(4))
                items.append({"depth": min(3, ind // 2), "ordered": lm2.group(2)[0].isdigit(),
                              "marker": lm2.group(2), "text": lm2.group(3)})
                i += 1
            blocks.append({"type": "list", "items": items})
            continue
        # table: header row followed by separator
        if "|" in line and i + 1 < len(lines) and TABLE_SEP.match(lines[i + 1]):
            flush_para()
            header = _split_table_row(line)
            rows = [header]
            i += 2
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                cells = _split_table_row(lines[i])
                if len(cells) < len(header):
                    cells += [""] * (len(header) - len(cells))
                rows.append(cells[:len(header)])
                i += 1
            blocks.append({"type": "table", "rows": rows})
            continue
        if not line.strip():
            flush_para()
            i += 1
            continue
        para.append(line)
        i += 1
    flush_para()
    return blocks


INLINE = re.compile(
    r"(?P<code>`+)(?P<codetext>.+?)(?P=code)"
    r"|\*\*(?P<bold>.+?)\*\*"
    r"|__(?P<bold2>.+?)__"
    r"|(?<!\*)\*(?P<italic>[^*\n]+?)\*(?!\*)"
    r"|(?<!_)_(?P<italic2>[^_\n]+?)_(?!_)"
    r"|~~(?P<strike>.+?)~~"
    r"|\[(?P<linktext>[^\]]+)\]\((?P<linkurl>[^)\s]+)\)"
)


def parse_inline_links(text):
    """Like parse_inline(), but link spans are ('link', text, url)."""
    out = []
    pos = 0
    for m in INLINE.finditer(text or ""):
        if m.start() > pos:
            out.append(("plain", text[pos:m.start()]))
        if m.group("codetext") is not None:
            c = m.group("codetext")
            if len(c) >= 2 and c.startswith(" ") and c.endswith(" "):
                c = c[1:-1]
            out.append(("code", c))
        elif m.group("bold") is not None:
            out.append(("bold", m.group("bold")))
        elif m.group("bold2") is not None:
            out.append(("bold", m.group("bold2")))
        elif m.group("italic") is not None:
            out.append(("italic", m.group("italic")))
        elif m.group("italic2") is not None:
            out.append(("italic", m.group("italic2")))
        elif m.group("strike") is not None:
            out.append(("strike", m.group("strike")))
        else:
            out.append(("link", m.group("linktext"), m.group("linkurl")))
        pos = m.end()
    if pos < len(text or ""):
        out.append(("plain", text[pos:]))
    return out or [("plain", text or "")]


def parse_inline(text):
    """Return [(style, text)] where style is plain/bold/italic/code/strike/link."""
    out = []
    pos = 0
    for m in INLINE.finditer(text or ""):
        if m.start() > pos:
            out.append(("plain", text[pos:m.start()]))
        if m.group("codetext") is not None:
            # inline code may contain spaces; strip one leading/trailing space pair
            c = m.group("codetext")
            if len(c) >= 2 and c.startswith(" ") and c.endswith(" "):
                c = c[1:-1]
            out.append(("code", c))
        elif m.group("bold") is not None:
            out.append(("bold", m.group("bold")))
        elif m.group("bold2") is not None:
            out.append(("bold", m.group("bold2")))
        elif m.group("italic") is not None:
            out.append(("italic", m.group("italic")))
        elif m.group("italic2") is not None:
            out.append(("italic", m.group("italic2")))
        elif m.group("strike") is not None:
            out.append(("strike", m.group("strike")))
        else:
            out.append(("link", m.group("linktext")))
        pos = m.end()
    if pos < len(text or ""):
        out.append(("plain", text[pos:]))
    return out or [("plain", text or "")]


# ---------------------------------------------------------- syntax highlighting
KEYWORDS = {
    "python": set("def class return if elif else for while in not and or import from as with try except finally raise "
                  "lambda pass break continue yield None True False async await global nonlocal assert del is".split()),
    "bash": set("if then else elif fi for while do done case esac function in local export echo cd ls cat grep sed awk "
                "curl python python3 sudo systemctl pip git mkdir cp mv rm chmod chown".split()),
    "sh": set("if then else elif fi for while do done case esac function in local export echo cd ls cat grep sed awk "
              "curl python python3 sudo systemctl pip git mkdir cp mv rm chmod chown".split()),
    "javascript": set("function const let var return if else for while class import from export default async await "
                      "try catch finally new this typeof null undefined true false".split()),
    "js": set("function const let var return if else for while class import from export default async await "
              "try catch finally new this typeof null undefined true false".split()),
    "json": set("true false null".split()),
}
TOKEN_RE = re.compile(
    r"(?P<comment>#[^\n]*|//[^\n]*)"
    r"|(?P<string>\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|`[^`]*`)"
    r"|(?P<number>\b\d+(?:\.\d+)?\b)"
    r"|(?P<word>[A-Za-z_][A-Za-z0-9_]*)"
    r"|(?P<space>\s+)"
    r"|(?P<other>.)"
)


def highlight(code, lang=""):
    """Return [(text, kind)] with kinds: plain, comment, string, number, keyword, punct."""
    lang = (lang or "").lower()
    keywords = KEYWORDS.get(lang, set())
    out = []
    for m in TOKEN_RE.finditer(code or ""):
        kind = m.lastgroup
        val = m.group(0)
        if kind == "word":
            kind = "keyword" if (val in keywords or (lang == "sql" and val.upper() in
                                   {"SELECT", "FROM", "WHERE", "INSERT", "UPDATE", "DELETE", "JOIN", "ORDER", "BY", "LIMIT"})) else "plain"
        elif kind == "space":
            kind = "plain"
        elif kind == "other":
            kind = "punct"
        out.append((val, kind))
    return out or [("", "plain")]


def table_text(rows):
    """Format a markdown table as aligned monospace text."""
    if not rows:
        return ""
    cols = max(len(r) for r in rows)
    widths = [0] * cols
    norm = []
    for r in rows:
        r = [str(c) for c in r] + [""] * (cols - len(r))
        norm.append(r)
        for i, c in enumerate(r):
            widths[i] = min(48, max(widths[i], len(c)))
    lines = []
    for ri, r in enumerate(norm):
        line = " | ".join(r[i][:widths[i]].ljust(widths[i]) for i in range(cols)).rstrip()
        lines.append(line)
        if ri == 0:
            lines.append("-+-".join("-" * widths[i] for i in range(cols)))
    return "\n".join(lines)


# --------------------------------------------------------------- Tk rendering
def configure_tags(widget, theme, base_size, mono_family="DejaVu Sans Mono"):
    """Configure text tags for rendering. theme keys: text, muted, accent, accent2, code_bg, line, card."""
    base = ("Sans", base_size)
    bold = ("Sans", base_size, "bold")
    italic = ("Sans", base_size, "italic")
    mono = (mono_family, max(8, base_size - 1))
    tags = {
        "md_plain": {"foreground": theme["text"]},
        "md_bold": {"foreground": theme["text"], "font": bold},
        "md_italic": {"foreground": theme["text"], "font": italic},
        "md_strike": {"foreground": theme["muted"], "overstrike": True},
        "md_code_inline": {"foreground": theme["accent2"], "font": mono, "background": theme["code_bg"]},
        "md_link": {"foreground": theme["accent"], "underline": True},
        "md_h1": {"foreground": theme["text"], "font": ("Sans", base_size + 6, "bold")},
        "md_h2": {"foreground": theme["text"], "font": ("Sans", base_size + 4, "bold")},
        "md_h3": {"foreground": theme["accent"], "font": ("Sans", base_size + 2, "bold")},
        "md_h4": {"foreground": theme["accent"], "font": ("Sans", base_size + 1, "bold")},
        "md_h5": {"foreground": theme["text"], "font": bold},
        "md_h6": {"foreground": theme["muted"], "font": bold},
        "md_quote": {"foreground": theme["muted"], "font": italic, "lmargin1": 14, "lmargin2": 14},
        "md_list": {"foreground": theme["text"], "lmargin1": 10, "lmargin2": 28},
        "md_list_item": {"foreground": theme["text"], "lmargin1": 28, "lmargin2": 46},
        "md_table": {"foreground": theme["text"], "font": mono, "background": theme["code_bg"]},
        "md_code": {"foreground": theme["text"], "font": mono, "background": theme["code_bg"]},
        "md_hr": {"foreground": theme["line"]},
        "md_meta": {"foreground": theme["muted"], "font": ("Sans", max(8, base_size - 1))},
        # syntax highlight
        "syn_keyword": {"foreground": theme["accent"], "font": mono, "background": theme["code_bg"]},
        "syn_string": {"foreground": theme["accent2"], "font": mono, "background": theme["code_bg"]},
        "syn_comment": {"foreground": theme["muted"], "font": mono, "background": theme["code_bg"]},
        "syn_number": {"foreground": theme.get("warn", theme["accent"]), "font": mono, "background": theme["code_bg"]},
        "syn_punct": {"foreground": theme["muted"], "font": mono, "background": theme["code_bg"]},
        "syn_plain": {"foreground": theme["text"], "font": mono, "background": theme["code_bg"]},
    }
    for name, kw in tags.items():
        widget.tag_configure(name, **kw)
    widget.configure(font=base)


def _insert_inline(widget, text):
    for style, chunk in parse_inline(text):
        widget.insert("end", chunk, "md_" + style)


def render_markdown(widget, text, theme, base_size, mono_family="DejaVu Sans Mono", on_link=None):
    """Render markdown into a Tk Text widget (state NORMAL while calling)."""
    configure_tags(widget, theme, base_size, mono_family)
    link_ranges = []
    for block in parse_blocks(text):
        kind = block["type"]
        if kind == "heading":
            lvl = block["level"]
            start = widget.index("end-1c")
            _insert_inline(widget, block["text"])
            widget.tag_add(f"md_h{min(6, max(1, lvl))}", start, "end-1c")
            widget.insert("end", "\n\n")
        elif kind == "paragraph":
            _insert_inline(widget, block["text"])
            widget.insert("end", "\n\n")
        elif kind == "quote":
            start = widget.index("end-1c")
            widget.insert("end", block["text"] + "\n\n")
            widget.tag_add("md_quote", start, "end-1c")
        elif kind == "list":
            for item in block["items"]:
                pad = item["depth"]
                marker = f"{item['marker']}" if item["ordered"] else "-"
                start = widget.index("end-1c")
                widget.insert("end", "  " * pad + marker + " ")
                _insert_inline(widget, item["text"])
                widget.tag_add("md_list_item" if pad else "md_list", start, "end-1c")
                widget.insert("end", "\n")
            widget.insert("end", "\n")
        elif kind == "table":
            widget.insert("end", table_text(block["rows"]) + "\n\n", "md_table")
        elif kind == "code":
            for val, tok in highlight(block["code"] + "\n", block["lang"]):
                widget.insert("end", val, "syn_" + tok)
            widget.insert("end", "\n")
        elif kind == "hr":
            widget.insert("end", "─" * 40 + "\n\n", "md_hr")
    return link_ranges
