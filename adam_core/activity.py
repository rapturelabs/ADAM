"""Canonical assistant activity state machine.

States are entered only from real application or backend events. No invented
progress, reasoning or percentages.
"""
import time

IDLE = "idle"
RECEIVING = "receiving"
CONNECTING = "connecting"
LOADING = "loading"
PROCESSING = "processing"
REASONING = "thinking"
GENERATING = "generating"
RESEARCHING = "searching"
TOOL = "tool"
SPEAKING = "speaking"
RECORDING = "recording"
COMPLETED = "complete"
CANCELLED = "cancelled"
DISCONNECTED = "disconnected"
ERROR = "error"

ACTIVE_STATES = {RECEIVING, CONNECTING, LOADING, PROCESSING, REASONING, GENERATING,
                 RESEARCHING, TOOL, SPEAKING, RECORDING}
FINAL_STATES = {COMPLETED, CANCELLED, DISCONNECTED, ERROR}

# state -> (label, color token)
STYLES = {
    IDLE: ("Ready", "muted"),
    RECEIVING: ("Receiving message", "accent2"),
    CONNECTING: ("Connecting to engine", "accent2"),
    LOADING: ("Loading model", "warn"),
    PROCESSING: ("Processing prompt", "accent"),
    REASONING: ("Thinking", "accent2"),
    GENERATING: ("Generating response", "accent"),
    RESEARCHING: ("Searching the internet", "accent"),
    TOOL: ("Running an approved tool", "accent"),
    SPEAKING: ("Speaking", "accent"),
    RECORDING: ("Listening to microphone", "accent"),
    COMPLETED: ("Complete", "success"),
    CANCELLED: ("Cancelled", "muted"),
    DISCONNECTED: ("Connection lost", "error"),
    ERROR: ("Error", "error"),
}


class ActivityController:
    """Holds the current activity state, status detail and elapsed time."""

    def __init__(self):
        self.state = IDLE
        self.detail = ""
        self.started = None
        self.elapsed = 0.0
        self.listeners = []
        self.changed_at = time.monotonic()

    def subscribe(self, fn):
        self.listeners.append(fn)

    def set(self, state, detail=""):
        if state not in STYLES:
            state = IDLE
        now = time.monotonic()
        if state in ACTIVE_STATES and self.started is None:
            self.started = now
        if state in FINAL_STATES or state == IDLE:
            if self.started is not None and state != IDLE:
                self.elapsed = now - self.started
            self.started = None if state != IDLE else self.started
            if state == IDLE:
                self.elapsed = 0.0
        self.state = state
        self.detail = detail or ""
        self.changed_at = now
        for fn in list(self.listeners):
            try:
                fn(state, self.detail)
            except Exception:
                pass

    def label(self):
        return STYLES.get(self.state, STYLES[IDLE])[0]

    def color_key(self):
        return STYLES.get(self.state, STYLES[IDLE])[1]

    def is_active(self):
        return self.state in ACTIVE_STATES

    def current_elapsed(self):
        if self.started is not None:
            return time.monotonic() - self.started
        return self.elapsed

    def status_text(self):
        label = self.label()
        if self.detail and self.detail != label:
            return f"{label} - {self.detail}"
        return label

    def elapsed_text(self):
        if self.state == IDLE:
            return ""
        return f"{self.current_elapsed():.1f}s"
