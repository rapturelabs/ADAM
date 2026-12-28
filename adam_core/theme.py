"""Design system for ADAM and ORACLE.

Central tokens: colors, typography, spacing (4px grid), radius, durations.
Components: RoundedButton, Emblem (state-driven vector emblem), ActivityIndicator,
Tooltip. All drawing is vector on Tk Canvas: no image files, no extra packages.
"""
import math
import re
import tkinter as tk

from .animation import DURATIONS, lerp, lerp_color, ease_out_cubic, clamp

SPACE = 4
RADIUS = 10
RADIUS_SMALL = 8

# --- Token palettes ---------------------------------------------------------
DARK = {
    "ADAM": {
        "bg": "#101014", "panel": "#19141F", "card": "#241B2B", "elevated": "#2E2337",
        "hover": "#2E2337", "pressed": "#3B2C46", "text": "#F0EDF3", "muted": "#A9A0B4",
        "accent": "#E65D91", "accent2": "#9865D9", "line": "#3A2D45", "selected": "#42263F",
        "code_bg": "#15111A", "user_bubble": "#33213D", "success": "#65E0A0",
        "warn": "#F2C46B", "error": "#FF7180", "focus": "#E65D91", "disabled": "#6D6478",
        "pressed_accent": "#B84772",
    },
    "ORACLE": {
        "bg": "#0E1413", "panel": "#15211E", "card": "#1D2C27", "elevated": "#263932",
        "hover": "#263932", "pressed": "#2F463E", "text": "#EAF4F0", "muted": "#9CB3AA",
        "accent": "#58E4BB", "accent2": "#65C7D5", "line": "#2D4540", "selected": "#1F4A42",
        "code_bg": "#0B1917", "user_bubble": "#1E3A34", "success": "#65E0A0",
        "warn": "#F2C46B", "error": "#FF7180", "focus": "#58E4BB", "disabled": "#657D75",
        "pressed_accent": "#3BB594",
    },
}
LIGHT = {
    "ADAM": {
        "bg": "#FBF7FC", "panel": "#F3ECF7", "card": "#FFFFFF", "elevated": "#FFFFFF",
        "hover": "#EADFF2", "pressed": "#DFCFE9", "text": "#2A1B30", "muted": "#7B6885",
        "accent": "#C2185B", "accent2": "#6D32D8", "line": "#E4D7EC", "selected": "#F3D5E4",
        "code_bg": "#F6F1FA", "user_bubble": "#EFE3F8", "success": "#168A5B",
        "warn": "#A86400", "error": "#C62828", "focus": "#C2185B", "disabled": "#A99BB2",
        "pressed_accent": "#9C1249",
    },
    "ORACLE": {
        "bg": "#F4FBF9", "panel": "#E6F4F0", "card": "#FFFFFF", "elevated": "#FFFFFF",
        "hover": "#D8ECE7", "pressed": "#C6DFD9", "text": "#12312D", "muted": "#5C7D77",
        "accent": "#0F8F70", "accent2": "#0A7F8A", "line": "#CFE8E2", "selected": "#CDEEE5",
        "code_bg": "#EEF9F6", "user_bubble": "#D9F3EC", "success": "#168A5B",
        "warn": "#A86400", "error": "#C62828", "focus": "#0F8F70", "disabled": "#9AB2AC",
        "pressed_accent": "#0B6F57",
    },
}
ACCENT_NAMES = {
    "ADAM": {"crimson": "#E65D91", "purple": "#9865D9", "rose": "#F472B6", "violet": "#8B5CF6"},
    "ORACLE": {"emerald": "#58E4BB", "aqua": "#65C7D5", "green": "#4ADE80", "teal": "#2DD4BF"},
}
TOKENS = {"space": SPACE, "radius": RADIUS, "radius_small": RADIUS_SMALL,
          "durations_ms": DURATIONS,
          "spacing": {"xs": 4, "sm": 8, "md": 12, "lg": 16, "xl": 24}}


def build_palette(assistant, settings):
    assistant = "ORACLE" if assistant == "ORACLE" else "ADAM"
    theme = settings.get("theme", "dark")
    p = dict((LIGHT if theme == "light" else DARK)[assistant])
    if theme == "custom":
        bg = settings.get("custom_bg") or ""
        if re.match(r"^#[0-9a-fA-F]{6}$", bg):
            p["bg"] = bg
            p["code_bg"] = lerp_color(bg, "#000000", 0.25) if not _is_light_hex(bg) else lerp_color(bg, "#ffffff", 0.5)
    accent = settings.get("accent_color") or ""
    if re.match(r"^#[0-9a-fA-F]{6}$", accent):
        p["accent"] = accent
        p["focus"] = accent
    p["name"] = assistant
    p["is_light"] = theme == "light"
    return p


def _is_light_hex(hex_color):
    try:
        c = hex_color.lstrip("#")
        r, g, b = int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
        return (0.299 * r + 0.587 * g + 0.114 * b) > 140
    except Exception:
        return False


def pick_fonts(root):
    try:
        from tkinter import font as tkfont
        fams = set(tkfont.families(root))
    except Exception:
        fams = set()
    sans = next((f for f in ("Inter", "Noto Sans", "Cantarell", "DejaVu Sans", "Liberation Sans") if f in fams), "Sans")
    mono = next((f for f in ("JetBrains Mono", "Noto Sans Mono", "DejaVu Sans Mono", "Liberation Mono") if f in fams), "Monospace")
    return {"sans": sans, "mono": mono}


def font(fonts, size, weight="normal", mono=False):
    return (fonts["mono"] if mono else fonts["sans"], size, weight)


def configure_ttk_styles(root, palette, fonts):
    from tkinter import ttk
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    style.configure("TCombobox", fieldbackground=palette["card"], background=palette["card"],
                    foreground=palette["text"], arrowcolor=palette["muted"],
                    selectbackground=palette["selected"], selectforeground=palette["text"],
                    bordercolor=palette["line"], lightcolor=palette["line"], darkcolor=palette["line"],
                    insertcolor=palette["text"], padding=4, relief="flat")
    style.map("TCombobox",
              fieldbackground=[("readonly", palette["card"]), ("active", palette["hover"]), ("disabled", palette["panel"])],
              foreground=[("readonly", palette["text"]), ("disabled", palette["muted"])],
              background=[("readonly", palette["card"]), ("active", palette["hover"])],
              selectbackground=[("readonly", palette["selected"])],
              selectforeground=[("readonly", palette["text"])],
              arrowcolor=[("active", palette["accent"])])
    root.option_add("*TCombobox*Listbox.background", palette["card"])
    root.option_add("*TCombobox*Listbox.foreground", palette["text"])
    root.option_add("*TCombobox*Listbox.selectBackground", palette["accent"])
    root.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
    root.option_add("*TCombobox*Listbox.font", (fonts["sans"], 10))
    style.configure("TScrollbar", background=palette["line"], troughcolor=palette["bg"],
                    bordercolor=palette["bg"], arrowcolor=palette["muted"], gripcount=0, relief="flat")
    style.map("TScrollbar", background=[("active", palette["muted"])])
    return style


def rounded_rect(canvas, x1, y1, x2, y2, r, **kwargs):
    r = max(0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
           x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return canvas.create_polygon(pts, smooth=True, **kwargs)


def _tkfont_measure(widget, text, fnt):
    from tkinter import font as tkfont
    return tkfont.Font(root=widget, font=fnt).measure(text)


class Tooltip:
    """Accessible tooltip: short text, appears after ~150 ms, no focus stealing."""

    def __init__(self, widget, text, palette, delay=150):
        self.widget = widget
        self.text = text
        self.palette = palette
        self.delay = delay
        self._after = None
        self._win = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def set_text(self, text):
        self.text = text

    def _schedule(self, _event=None):
        self._cancel()
        self._after = self.widget.after(self.delay, self._show)

    def _cancel(self):
        if self._after is not None:
            try:
                self.widget.after_cancel(self._after)
            except Exception:
                pass
            self._after = None

    def _show(self):
        self._after = None
        if self._win is not None or not self.text:
            return
        try:
            x = self.widget.winfo_rootx() + 8
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
        except tk.TclError:
            return
        p = self.palette
        self._win = tk.Toplevel(self.widget)
        self._win.wm_overrideredirect(True)
        self._win.configure(bg=p["line"])
        try:
            self._win.attributes("-alpha", 0.0)
        except tk.TclError:
            pass
        tk.Label(self._win, text=self.text, bg=p["elevated"], fg=p["text"], padx=8, pady=4,
                 font=("Sans", 9), justify="left").pack(padx=1, pady=1)
        self._win.update_idletasks()
        try:
            sw = self.widget.winfo_screenwidth()
            if x + self._win.winfo_reqwidth() > sw - 8:
                x = max(8, sw - self._win.winfo_reqwidth() - 8)
        except Exception:
            pass
        self._win.wm_geometry(f"+{int(x)}+{int(y)}")
        self._fade(0.95, 0.15)

    def _fade(self, target, step):
        if self._win is None:
            return
        try:
            a = float(self._win.attributes("-alpha"))
            a = min(target, a + step)
            self._win.attributes("-alpha", a)
            if a < target:
                self._win.after(16, lambda: self._fade(target, step))
        except Exception:
            pass

    def _hide(self, _event=None):
        self._cancel()
        if self._win is not None:
            try:
                self._win.destroy()
            except Exception:
                pass
            self._win = None


class RoundedButton(tk.Canvas):
    """Canvas-drawn rounded button with animated hover/press feedback."""

    def __init__(self, parent, text, command, palette, *, controller=None, kind="secondary",
                 height=34, width=None, padx=14, radius=RADIUS_SMALL, tooltip=None,
                 font_size=10, bold=True, fonts=None):
        self.palette = palette
        self.kind = kind
        self.command = command
        self.controller = controller
        self.radius = radius
        self.padx = padx
        self.tooltip_text = tooltip
        self.enabled = True
        self.hover_t = 0.0
        self.press_t = 0.0
        self.text = text
        self._font_family = fonts["sans"] if fonts else "Sans"
        self._font_size = font_size
        self._font_bold = bold
        bg = parent.cget("bg") if "bg" in parent.keys() else palette["bg"]
        super().__init__(parent, highlightthickness=0, bd=0, bg=bg, height=height, cursor="hand2")
        self._height = height
        self._measure()
        self.configure(width=width or self._natural_width)
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Enter>", self._on_enter, add="+")
        self.bind("<Leave>", self._on_leave, add="+")
        self.bind("<ButtonPress-1>", self._on_press, add="+")
        self.bind("<ButtonRelease-1>", self._on_release, add="+")
        self.tooltip = Tooltip(self, tooltip, palette) if tooltip else None
        self._draw()

    def _measure(self):
        try:
            w = _tkfont_measure(self, self.text, (self._font_family, self._font_size,
                                                  "bold" if self._font_bold else "normal"))
        except Exception:
            w = len(self.text) * 7
        self._natural_width = w + self.padx * 2

    def apply_theme(self, palette, fonts=None, size=None):
        self.palette = palette
        if fonts:
            self._font_family = fonts["sans"]
        if size:
            self._font_size = size
        try:
            self.configure(bg=self.master.cget("bg"))
        except Exception:
            pass
        self._measure()
        self.configure(width=self._natural_width)
        if self.tooltip:
            self.tooltip.palette = palette
        self._draw()

    def set_enabled(self, enabled):
        self.enabled = bool(enabled)
        self.configure(cursor="hand2" if enabled else "arrow")
        self._draw()

    def set_text(self, text):
        self.text = text
        self._measure()
        self.configure(width=max(self._natural_width, self.winfo_width()))
        self._draw()

    def set_kind(self, kind):
        self.kind = kind
        self._draw()

    def set_active(self, active):
        """For toggle buttons: primary when active, ghost otherwise."""
        self.kind = "primary" if active else "ghost"
        self._draw()

    def _animate(self, key, from_v, to_v, ms, setter):
        if self.controller is not None:
            self.controller.animate(key, from_v, to_v, ms, setter, ease_out_cubic)
        else:
            setter(to_v)

    def _colors(self, press=0.0):
        p = self.palette
        if not self.enabled:
            return p["panel"], p["disabled"]
        if self.kind == "primary":
            fill = lerp_color(p["accent"], p["accent2"], self.hover_t * 0.6)
            if press:
                fill = p["pressed_accent"]
            return fill, "#ffffff"
        if self.kind == "ghost":
            fill = lerp_color(p["bg"], p["hover"], self.hover_t)
            if press:
                fill = p["pressed"]
            fg = lerp_color(p["muted"], p["text"], self.hover_t)
            return fill, fg
        if self.kind == "danger":
            fill = lerp_color(p["error"], "#ff3b4e", self.hover_t * 0.5)
            if press:
                fill = "#c62828"
            return fill, "#ffffff"
        if self.kind == "chip":
            fill = lerp_color(p["card"], p["elevated"], self.hover_t)
            return fill, p["text"]
        fill = lerp_color(p["card"], p["hover"], self.hover_t)
        if press:
            fill = p["pressed"]
        return fill, p["text"]

    def _draw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        if w <= 1:
            w, h = self._natural_width, self._height
        fill, fg = self._colors(self.press_t)
        outline = self.palette["line"] if self.kind == "secondary" and self.enabled else ""
        if self.kind == "ghost" and self.hover_t < 0.03:
            outline = ""
        rounded_rect(self, 1, 1, w - 1, h - 1, self.radius, fill=fill, outline=outline)
        if self.enabled and self.kind == "primary":
            # subtle focus ring
            rounded_rect(self, 2, 2, w - 2, h - 2, max(1, self.radius - 1), fill="", outline=self.palette["focus"], width=1)
        self.create_text(w / 2, h / 2, text=self.text, fill=fg,
                         font=(self._font_family, self._font_size, "bold" if self._font_bold else "normal"))

    def _on_enter(self, _e):
        if not self.enabled:
            return
        self._animate(f"btn-hover-{id(self)}", self.hover_t, 1.0, DURATIONS["hover"], self._set_hover)

    def _set_hover(self, v):
        self.hover_t = v
        self._draw()

    def _on_leave(self, _e):
        self._animate(f"btn-hover-{id(self)}", self.hover_t, 0.0, DURATIONS["hover"], self._set_hover)

    def _on_press(self, _e):
        if not self.enabled:
            return
        self._animate(f"btn-press-{id(self)}", 0.0, 1.0, DURATIONS["press"], self._set_press, )

    def _set_press(self, v):
        self.press_t = v
        self._draw()

    def _on_release(self, e):
        if not self.enabled:
            return
        self._set_press(0.0)
        # only trigger if pointer is still inside the button
        if 0 <= e.x <= self.winfo_width() and 0 <= e.y <= self.winfo_height():
            if self.command:
                self.command()


# ---------------------------------------------------------------- Activity UI
ACTIVITY_STYLES = {
    "idle": ("Ready", "muted"),
    "receiving": ("Receiving message", "accent2"),
    "connecting": ("Connecting to engine", "accent2"),
    "loading": ("Loading model", "warn"),
    "processing": ("Processing prompt", "accent"),
    "thinking": ("Thinking", "accent2"),
    "generating": ("Generating response", "accent"),
    "searching": ("Searching the internet", "accent"),
    "tool": ("Running an approved tool", "accent"),
    "speaking": ("Speaking", "accent"),
    "recording": ("Listening to microphone", "accent"),
    "complete": ("Complete", "success"),
    "cancelled": ("Cancelled", "muted"),
    "disconnected": ("Connection lost", "error"),
    "error": ("Error", "error"),
}


class ActivityIndicator(tk.Canvas):
    """Small animated activity marker driven by the shared scheduler."""

    def __init__(self, parent, palette, size=24, bg=None):
        self.palette = palette
        self.size = size
        self.state = "idle"
        self.last_draw = 0.0
        self.interval = 1.0 / 30.0
        super().__init__(parent, width=size, height=size, highlightthickness=0, bd=0,
                         bg=bg or (parent.cget("bg") if "bg" in parent.keys() else palette["bg"]))
        self._draw(0.0)

    def apply_palette(self, palette, bg=None):
        self.palette = palette
        if bg:
            self.configure(bg=bg)
        self._draw(0.0)

    def set_state(self, state):
        self.state = state if state in ACTIVITY_STYLES else "idle"
        self._draw(0.0)

    def tick(self, now):
        if self.state in ("idle", "complete", "cancelled", "error", "disconnected"):
            return
        if now - self.last_draw < self.interval:
            return
        self.last_draw = now
        self._draw(now)

    def _draw(self, now):
        self.delete("all")
        p = self.palette
        c = self.size / 2
        label, color_key = ACTIVITY_STYLES.get(self.state, ACTIVITY_STYLES["idle"])
        color = p.get(color_key, p["accent"])
        if self.state in ("idle", "cancelled"):
            self.create_oval(c - 4, c - 4, c + 4, c + 4, fill=color, outline="")
            return
        if self.state == "complete":
            self.create_oval(c - 7, c - 7, c + 7, c + 7, fill="", outline=color, width=1.8)
            self.create_text(c, c, text="✓", fill=color, font=(("Sans"), 8, "bold"))
            return
        if self.state in ("error", "disconnected"):
            self.create_oval(c - 8, c - 8, c + 8, c + 8, fill="", outline=color, width=1.8)
            self.create_text(c, c, text="!", fill=color, font=("Sans", 10, "bold"))
            return
        start = (now * 140.0) % 360
        self.create_oval(c - 8, c - 8, c + 8, c + 8, outline=p["line"], width=2)
        self.create_arc(c - 8, c - 8, c + 8, c + 8, start=start, extent=110, style="arc",
                        outline=color, width=2.4)
        pulse = 1.6 + 1.2 * (0.5 + 0.5 * math.sin(now * 5.0))
        self.create_oval(c - pulse, c - pulse, c + pulse, c + pulse, fill=color, outline="")


# -------------------------------------------------------------------- Emblems
class Emblem(tk.Canvas):
    """Vector assistant emblem. ADAM: geometric hexagon. ORACLE: orbital rings.
    Reacts only to the actual activity state passed by the app."""

    def __init__(self, parent, assistant, palette, size=40, bg=None, state="idle",
                 animated=True, static_icon=False):
        self.assistant = "ORACLE" if assistant == "ORACLE" else "ADAM"
        self.palette = palette
        self.size = size
        self.state = state
        self.animated = animated
        self.static_icon = static_icon
        self.audio_level = 0.0
        self._last = -1.0
        self.interval = 1.0 / 30.0
        bg_color = bg or (parent.cget("bg") if "bg" in parent.keys() else palette["bg"])
        super().__init__(parent, width=size, height=size, highlightthickness=0, bd=0, bg=bg_color)
        self._draw(0.0)

    def apply_palette(self, palette, bg=None):
        self.palette = palette
        if bg:
            self.configure(bg=bg)
        self._draw(0.0)

    def set_state(self, state):
        if state == self.state:
            return
        self.state = state
        self._last = -1.0
        self._draw(0.0)

    def set_audio_level(self, level):
        """Feed real audio envelope (0..1) while speaking. Smoothed."""

    def feed_audio(self, level, now):
        level = clamp(float(level))
        self.audio_level += (level - self.audio_level) * 0.25

    def tick(self, now):
        if not self.animated or self.static_icon:
            return
        if self.state == "idle":
            # gentle breathing at ~10 fps is enough and saves CPU
            if now - self._last < max(0.08, self.interval * 2):
                return
        elif now - self._last < self.interval:
            return
        self._last = now
        self._draw(now)

    def _draw(self, now):
        self.delete("all")
        p = self.palette
        s = self.size
        c = s / 2
        st = self.state
        t = now
        if st == "idle":
            keep = clamp(0.004 * (t % 60.0))
            self._base_emblem(c, 1.0 + 0.04 * (0.5 + 0.5 * math.sin(2 * math.pi * t / 3.2)), 0.0, glow=0.12)
            return
        if st == "cancelled":
            self._base_emblem(c, 1.0, 0.0, dim=0.55)
            return
        if st == "disconnected":
            self._base_emblem(c, 1.0, 0.0, dim=0.45, force_gray=True)
            self.create_line(c - 5, c + 5, c + 5, c - 5, fill=p["muted"], width=1.5)
            return
        if st == "error":
            self._base_emblem(c, 1.0, 0.0, dim=0.7, override=p["error"])
            self.create_oval(c - s * 0.44, c - s * 0.44, c + s * 0.44, c + s * 0.44,
                             outline=p["error"], width=1.5)
            self.create_text(c, c, text="!", fill=p["error"], font=("Sans", max(9, int(s * 0.3)), "bold"))
            return
        if st == "complete":
            pulse = 1.0 + 0.06 * math.exp(-((t % 1.0) * 5.0))
            self._base_emblem(c, pulse, 0.0)
            self.create_oval(c - s * 0.46, c - s * 0.46, c + s * 0.46, c + s * 0.46,
                             outline=p["success"], width=1.8)
            self.create_text(c, c, text="✓", fill=p["success"], font=("Sans", max(10, int(s * 0.36)), "bold"))
            return
        if st == "receiving":
            phase = (t % 0.45) / 0.45
            r = s * (0.52 - 0.16 * phase)
            self._base_emblem(c, 1.0 + 0.03 * (1 - phase), 0.0)
            self.create_oval(c - r, c - r, c + r, c + r, outline=lerp_color(p["accent2"], p["bg"], phase), width=2)
            return
        if st in ("connecting", "processing", "loading", "searching", "tool"):
            if st == "connecting":
                period, extent, rr = 2.0, 95, 0.48
            elif st == "processing":
                period, extent, rr = 1.5, 120, 0.46
            elif st == "loading":
                period, extent, rr = 4.0, 60, 0.49
            elif st == "searching":
                period, extent, rr = 2.2, 50, 0.48
            else:
                period, extent, rr = 3.0, 40, 0.47
            self._base_emblem(c, 1.0, 0.0, glow=0.10)
            r = s * rr
            start = (t / period * 360.0) % 360
            color = lerp_color(p["accent"], p["accent2"], 0.5 + 0.5 * math.sin(t * 2.0)) if st == "processing" else p["accent2"]
            self.create_oval(c - r, c - r, c + r, c + r, outline=p["line"], width=1.5)
            self.create_arc(c - r, c - r, c + r, c + r, start=start, extent=extent, style="arc",
                            outline=color, width=2.4)
            if st in ("loading", "searching", "tool"):
                ang = math.radians(start + 180)
                self.create_oval(c + r * 0.86 * math.cos(ang) - 2, c + r * 0.86 * math.sin(ang) - 2,
                                 c + r * 0.86 * math.cos(ang) + 2, c + r * 0.86 * math.sin(ang) + 2,
                                 fill=p["accent"], outline="")
            return
        if st == "thinking":
            self._base_emblem(c, 1.0, 0.0, glow=0.28)
            for k in range(3):
                ph = ((t / 2.0) + k / 3.0) % 1.0
                r = s * (0.34 + 0.24 * ph)
                color = lerp_color(p["accent2"], p["bg"], ph)
                self.create_oval(c - r, c - r, c + r, c + r, outline=color, width=1.6)
            return
        if st == "generating":
            self._base_emblem(c, 1.0 + 0.015 * math.sin(t * 6.0), 0.0)
            for k in range(2):
                ph = ((t / 1.2) + k * 0.5) % 1.0
                r = s * (0.32 + 0.2 * ph)
                self.create_oval(c - r, c - r, c + r, c + r, outline=lerp_color(p["accent"], p["bg"], ph), width=1.6)
            return
        if st == "speaking":
            self._base_emblem(c, 1.0 + 0.02 * self.audio_level, 0.0)
            bars = 5
            bw = max(2.0, s * 0.07)
            base_y = c + s * 0.36
            max_h = s * 0.26
            for i in range(bars):
                wobble = 0.55 + 0.45 * abs(math.sin(t * 5.0 + i * 1.3))
                h = max(1.5, max_h * self.audio_level * wobble)
                x = c + (i - (bars - 1) / 2) * (bw + 2.5)
                self.create_rectangle(x - bw / 2, base_y - h, x + bw / 2, base_y,
                                      fill=p["accent"], outline="")
            return
        if st == "recording":
            pulse = 0.5 + 0.5 * math.sin(t * 4.0)
            self._base_emblem(c, 1.0, 0.0)
            self.create_oval(c - s * 0.48, c - s * 0.48, c + s * 0.48, c + s * 0.48,
                             outline=lerp_color(p["bg"], p["error"], 0.4 + 0.4 * pulse), width=2)
            return
        self._base_emblem(c, 1.0, 0.0)

    def _base_emblem(self, c, scale, rotation, glow=0.0, dim=0.0, force_gray=False, override=None):
        p = self.palette
        s = self.size
        accent = override or (lerp_color(p["accent"], p["bg"], dim) if dim else p["accent"])
        accent2 = lerp_color(p["accent2"], p["bg"], dim) if dim else p["accent2"]
        if force_gray:
            accent = lerp_color(p["muted"], p["bg"], 0.3)
            accent2 = lerp_color(p["muted"], p["bg"], 0.5)
        r = (s / 2 - 2.5) * scale
        if self.assistant == "ADAM":
            # geometric hexagon emblem
            pts_outer = []
            pts_inner = []
            for k in range(6):
                a = math.radians(60 * k - 90)
                pts_outer += [c + r * math.cos(a), c + r * math.sin(a)]
                pts_inner += [c + r * 0.56 * math.cos(a), c + r * 0.56 * math.sin(a)]
            if glow:
                g = r + 2.0 + glow * 4.0
                gr = []
                for k in range(6):
                    a = math.radians(60 * k - 90)
                    gr += [c + g * math.cos(a), c + g * math.sin(a)]
                self.create_polygon(gr, fill="", outline=lerp_color(p["accent2"], p["bg"], 0.55), width=1)
            self.create_polygon(pts_outer, fill=accent, outline=accent2, width=1.5)
            self.create_polygon(pts_inner, fill=p["bg"], outline="")
            self.create_polygon(
                [c, c - r * 0.34, c + r * 0.30, c + r * 0.22, c - r * 0.30, c + r * 0.22],
                fill=accent2 if not force_gray else lerp_color(accent2, p["bg"], 0.4), outline="")
        else:
            # circular orbital emblem with two rings
            if glow:
                g = r + 2.0 + glow * 4.0
                self.create_oval(c - g, c - g, c + g, c + g,
                                 outline=lerp_color(p["accent2"], p["bg"], 0.55), width=1)
            self.create_oval(c - r, c - r, c + r, c + r, fill=accent, outline=accent2, width=1.5)
            self.create_oval(c - r * 0.58, c - r * 0.58, c + r * 0.58, c + r * 0.58, fill=p["bg"], outline="")
            self.create_oval(c - r * 0.26, c - r * 0.26, c + r * 0.26, c + r * 0.26, fill=accent2, outline="")
            # orbital ellipse (rotated)
            rx, ry = r * 1.0, r * 0.36
            pts = []
            for k in range(24):
                a = 2 * math.pi * k / 24
                x = rx * math.cos(a)
                y = ry * math.sin(a)
                rot = math.radians(-25)
                pts += [c + x * math.cos(rot) - y * math.sin(rot), c + x * math.sin(rot) + y * math.cos(rot)]
            self.create_line(pts + [pts[0], pts[1]], fill=accent2, width=1.4, smooth=True)


# backward compatible alias
Avatar = Emblem
