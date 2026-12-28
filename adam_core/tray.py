"""Optional system tray integration.

Uses pystray + Pillow when installed in an isolated environment (for example
~/.local/share/<assistant>-native/venv or the user's site-packages). When not
available, the application starts normally and reports tray status without
failing. Tray callbacks are plain callables; the app routes them through its
thread-safe event queue.
"""
import threading


class TrayController:
    def __init__(self, assistant, callbacks, *, title=None, image_factory=None):
        self.assistant = assistant
        self.callbacks = dict(callbacks or {})
        self.title = title or f"{assistant} — Personal AI"
        self._icon = None
        self._thread = None
        self._image_factory = image_factory
        self._status = {"connecting": False, "busy": False, "connected": "", "activity": "Ready"}
        self._lock = threading.Lock()
        self._available = self._detect()

    @staticmethod
    def _detect():
        try:
            import pystray  # noqa: F401
            from PIL import Image  # noqa: F401
            return True
        except Exception:
            return False

    def available(self):
        return self._available

    def set_status(self, **status):
        with self._lock:
            self._status.update(status)
        self._refresh()

    def status(self):
        with self._lock:
            return dict(self._status)

    def build_menu_items(self):
        """Return menu description [(label, action, enabled, checked)] for tests/UI."""
        st = self.status()
        c = self.callbacks
        items = [
            (f"{self.assistant} — {st.get('connected') or 'local'} · {'busy' if st.get('busy') else 'idle'}",
             None, False, False),
            (f"Activity: {st.get('activity', 'Ready')}", None, False, False),
            ("Show window", c.get("show"), True, False),
            ("Hide window", c.get("hide"), True, False),
            ("New conversation", c.get("new_chat"), True, False),
            ("Stop generation", c.get("stop_generation"), bool(st.get("busy")), False),
            ("Settings…", c.get("settings"), True, False),
            ("Exit", c.get("quit"), True, False),
        ]
        return items

    def _make_image(self):
        if self._image_factory is not None:
            return self._image_factory(self.assistant)
        from PIL import Image, ImageDraw
        color = (230, 93, 145) if self.assistant == "ADAM" else (88, 228, 187)
        bg = (16, 16, 20) if self.assistant == "ADAM" else (14, 20, 19)
        img = Image.new("RGBA", (64, 64), bg + (255,))
        d = ImageDraw.Draw(img)
        d.ellipse((6, 6, 58, 58), outline=color + (255,), width=4)
        d.ellipse((24, 24, 40, 40), fill=color + (255,))
        return img

    def start(self):
        """Start the tray icon in a background thread. Returns True if started."""
        if not self._available or self._icon is not None:
            return self._icon is not None
        try:
            import pystray
        except Exception:
            self._available = False
            return False
        try:
            image = self._make_image()

            def build_item(item):
                label, action, enabled, checked = item
                if action is None:
                    return pystray.MenuItem(label, None, enabled=False)
                return pystray.MenuItem(label, lambda _icon, _item: self._invoke(action), enabled=enabled)

            def make_menu():
                return pystray.Menu(*[build_item(i) for i in self.build_menu_items()])

            self._icon = pystray.Icon(
                f"{self.assistant.lower()}-native",
                image,
                self.title,
                menu=pystray.Menu(lambda: tuple(build_item(i) for i in self.build_menu_items())),
            )
            self._thread = threading.Thread(target=self._run, daemon=True, name="tray")
            self._thread.start()
            return True
        except Exception:
            self._icon = None
            self._available = False
            return False

    def _run(self):
        try:
            self._icon.run()
        except Exception:
            pass

    def _invoke(self, callback):
        try:
            callback()
        except Exception:
            pass

    def _refresh(self):
        icon = self._icon
        if icon is None:
            return
        try:
            cursor = self.status()
            icon.title = f"{self.assistant} · {cursor.get('connected') or 'local'} · {'busy' if cursor.get('busy') else 'idle'}"
            icon.update_menu()
        except Exception:
            pass

    def stop(self):
        icon, self._icon = self._icon, None
        self._thread = None
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass
