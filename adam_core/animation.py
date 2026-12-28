"""Unified animation controller for Tkinter.

One shared scheduler, interruptible tweens, cubic easing, color interpolation
and animation profiles (off, reduced, balanced, smooth, adaptive). No extra
threads: frames are scheduled with Tk's own event loop.
"""
import time

PROFILES = {
    "off": 0,
    "reduced": 10,
    "balanced": 30,
    "smooth": 60,
    "adaptive": 30,
}
ADAPTIVE_LOW_FPS = 12


def clamp(v, lo=0.0, hi=1.0):
    return lo if v < lo else hi if v > hi else v


def ease_out_cubic(t):
    t = clamp(t)
    return 1.0 - (1.0 - t) ** 3


def ease_in_cubic(t):
    t = clamp(t)
    return t ** 3


def ease_in_out_cubic(t):
    t = clamp(t)
    if t < 0.5:
        return 4.0 * t * t * t
    return 1.0 - (-2.0 * t + 2.0) ** 3 / 2.0


def lerp(a, b, t):
    return a + (b - a) * t


def _hex_to_rgb(c):
    c = c.lstrip("#")
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)


def lerp_color(c1, c2, t):
    """Interpolate two #rrggbb colors. Returns c1/c2 unchanged if not hex."""
    try:
        r1, g1, b1 = _hex_to_rgb(c1)
        r2, g2, b2 = _hex_to_rgb(c2)
    except (ValueError, AttributeError, IndexError):
        return c2 if t >= 0.5 else c1
    t = clamp(t)
    return "#%02x%02x%02x" % (round(lerp(r1, r2, t)), round(lerp(g1, g2, t)), round(lerp(b1, b2, t)))


DURATIONS = {
    "hover": 120, "press": 80, "tooltip": 150, "dropdown": 160, "message": 200,
    "sidebar": 250, "settings": 220, "dialog": 210, "assistant": 300, "startup": 650,
    "fade": 140, "composer": 160,
}


class _Tween:
    __slots__ = ("key", "from_v", "to_v", "start", "duration", "ease", "on_update",
                 "on_done", "current", "kind")

    def __init__(self, key, from_v, to_v, duration, ease, on_update, on_done, kind="float"):
        self.key = key
        self.from_v = from_v
        self.to_v = to_v
        self.start = time.monotonic()
        self.duration = max(0.001, duration)
        self.ease = ease
        self.on_update = on_update
        self.on_done = on_done
        self.current = from_v
        self.kind = kind


class AnimationController:
    """One scheduler for every transition and decorative ticker."""

    def __init__(self, root, profile="balanced", animations_enabled=True, pressure=None):
        self.root = root
        self.profile = profile if profile in PROFILES else "balanced"
        self.animations_enabled = animations_enabled
        self.pressure = pressure or (lambda: False)
        self.tweens = {}
        self.tickers = {}
        self._after_id = None
        self._last = 0.0
        self.running = False
        self.frames = 0
        self.frame_time_total = 0.0
        self.paused_ticks = 0
        self._next_ticker = 0
        # When the app is idle, decorative tickers only need ~10 fps (gentle
        # breathing). Tweens and active states still run at the profile rate.
        self.low_power = False

    # ------------------------------------------------------------- config
    def fps(self):
        if not self.animations_enabled:
            return 0
        base = PROFILES.get(self.profile, 30)
        if base == 0:
            return 0
        if self.profile == "adaptive":
            val = ADAPTIVE_LOW_FPS if self.pressure() else base
        elif self.profile in ("smooth", "balanced") and self.pressure():
            val = max(ADAPTIVE_LOW_FPS, base // 2)
        else:
            val = base
        if self.low_power and not self.tweens:
            val = min(val, 10)
        return val

    def wake(self):
        """Resume the full animation rate immediately after an idle period."""
        if self._after_id is not None and self.active() and not self.low_power:
            self._schedule(0)

    def set_profile(self, profile, animations_enabled=True):
        self.profile = profile if profile in PROFILES else "balanced"
        self.animations_enabled = bool(animations_enabled)
        if self.fps() == 0:
            self.cancel_all()
        self._reschedule()

    def active(self):
        return self.fps() > 0

    # ------------------------------------------------------------- tweens
    def animate(self, key, from_v, to_v, duration_ms, on_update, easing=ease_out_cubic,
                on_done=None, kind="float"):
        """Start or retarget a tween. A repeated key continues smoothly from its
        current value (interruptible)."""
        if not self.active():
            try:
                on_update(to_v)
            except Exception:
                pass
            if on_done:
                try:
                    on_done()
                except Exception:
                    pass
            return None
        old = self.tweens.get(key)
        if old is not None:
            from_v = old.current  # continue from the current animated state
        tw = _Tween(key, from_v, to_v, duration_ms / 1000.0, easing, on_update, on_done, kind)
        self.tweens[key] = tw
        # A running low-power idle timer must switch to full frame rate now.
        if self._after_id is not None:
            self._schedule(0)
        else:
            self._kick()
        return key

    def cancel(self, key):
        self.tweens.pop(key, None)

    def cancel_all(self):
        self.tweens.clear()

    def is_animating(self, key=None):
        if key is None:
            return bool(self.tweens)
        return key in self.tweens

    # ------------------------------------------------------------ tickers
    def add_ticker(self, key, fn):
        """fn(now) is called at most once per animation frame while visible."""
        self.tickers[key] = fn
        self._kick()

    def remove_ticker(self, key):
        self.tickers.pop(key, None)

    # ---------------------------------------------------------- scheduling
    def _kick(self):
        if self._after_id is None and (self.tweens or self.tickers):
            self._schedule(0)

    def _schedule(self, delay_ms):
        if self._after_id is not None:
            try:
                self.root.after_cancel(self._after_id)
            except Exception:
                pass
        self._after_id = self.root.after(max(0, int(delay_ms)), self._tick)

    def _reschedule(self):
        if self._after_id is not None:
            try:
                self.root.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None
        if self.active() and (self.tweens or self.tickers):
            self._schedule(0)

    def _visible(self):
        try:
            if self.root.state() == "iconic":
                return False
            if not self.root.winfo_viewable():
                return False
        except Exception:
            return False
        return True

    def _tick(self):
        self._after_id = None
        now = time.monotonic()
        if not self._visible():
            self.paused_ticks += 1
            self._schedule(150)
            return
        fps = self.fps()
        if fps <= 0:
            # animations off: finish tweens immediately, stop ticking
            for tw in list(self.tweens.values()):
                try:
                    tw.on_update(tw.to_v)
                    if tw.on_done:
                        tw.on_done()
                except Exception:
                    pass
            self.tweens.clear()
            return
        started = time.monotonic()
        # tweens
        done = []
        for key, tw in list(self.tweens.items()):
            t = (now - tw.start) / tw.duration
            e = tw.ease(t)
            try:
                if tw.kind == "color":
                    val = lerp_color(tw.from_v, tw.to_v, e)
                elif tw.kind == "int":
                    val = int(round(lerp(tw.from_v, tw.to_v, e)))
                else:
                    val = lerp(tw.from_v, tw.to_v, e)
                tw.current = val
                tw.on_update(val)
            except Exception:
                done.append(key)
                continue
            if t >= 1.0:
                done.append(key)
                if tw.on_done:
                    try:
                        tw.on_done()
                    except Exception:
                        pass
        for key in done:
            if key in self.tweens and self.tweens[key].current == self.tweens[key].to_v:
                self.tweens.pop(key, None)
        # decorative tickers at a lower rate than tween frames is not needed;
        # each ticker can throttle itself using the `now` argument.
        if self.tickers:
            for fn in list(self.tickers.values()):
                try:
                    fn(now)
                except Exception:
                    pass
        self.frames += 1
        self.frame_time_total += time.monotonic() - started
        if self.tweens or self.tickers:
            self._schedule(1000.0 / fps)
        else:
            self._last = now

    def stop(self):
        if self._after_id is not None:
            try:
                self.root.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None
        self.tweens.clear()

    def overhead_ms(self):
        if not self.frames:
            return 0.0
        return round(1000.0 * self.frame_time_total / self.frames, 3)
