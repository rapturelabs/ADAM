"""Allowlisted voice commands and permission checks.

Ordinary speech is conversation. Only the explicit commands below can cause a
UI action. Wake-word detection is not identity authentication; destructive or
consequential actions require an explicit confirmation callback from the user.
"""
import re

# command -> (min permission, confirmation required, description)
COMMANDS = {
    "open_assistant": ("read", False, "Open the assistant window"),
    "new_conversation": ("read", False, "Start a new conversation"),
    "stop_speaking": ("read", False, "Stop speaking"),
    "cancel_response": ("read", False, "Cancel the current response"),
    "repeat_last": ("read", False, "Repeat the last response"),
    "switch_adam": ("ui", False, "Switch to ADAM"),
    "switch_oracle": ("ui", False, "Switch to ORACLE"),
    "auto_mode": ("ui", False, "Enable Auto engine mode"),
    "search_conversations": ("read", False, "Search conversations"),
    "connection_status": ("read", False, "Check connection status"),
    "sync_now": ("write", True, "Synchronize now"),
    "open_app": ("write", True, "Open an approved application"),
    "computer_health": ("read", False, "Check computer health"),
    "stop_listening": ("read", False, "Stop listening"),
    "sleep": ("read", False, "Go to sleep (wait for wake word)"),
}

APPROVED_APPS = {
    "browser": ["xdg-open", "https://localhost"],
    "files": ["xdg-open", "."],
    "editor": ["xdg-open", "."],
    "calculator": ["gnome-calculator"],
    "settings": ["systemsettings"],
}

_PATTERNS = [
    ("stop_listening", r"^(?:stop listening|mute microphone|mute|stop mic)$"),
    ("stop_speaking", r"^(?:stop talking|stop speaking|be quiet|silence)$"),
    ("cancel_response", r"^(?:cancel(?: the)? response|cancel(?: the)? request|stop generation|stop)$"),
    ("repeat_last", r"^(?:repeat(?: that| the last response)?|say that again)$"),
    ("open_assistant", r"^(?:open assistant|show assistant|open window)$"),
    ("new_conversation", r"^(?:new conversation|start (?:a )?new chat|new chat)$"),
    ("switch_adam", r"^(?:switch to adam|use adam mode|adam mode)$"),
    ("switch_oracle", r"^(?:switch to oracle|use oracle mode|oracle mode)$"),
    ("auto_mode", r"^(?:auto mode|enable auto|use auto mode)$"),
    ("search_conversations", r"^(?:search conversations?(?: for)?|find conversations?(?: about| for)?)(?:\s+(.*))?$"),
    ("connection_status", r"^(?:check connection(?: status)?|connection status|engine status)$"),
    ("sync_now", r"^(?:synchroni[sz]e now|sync now|start syncing|synchroni[sz]e)$"),
    ("open_app", r"^(?:open|launch)\s+(?:the\s+)?([a-z][a-z ]{0,20})$"),
    ("computer_health", r"^(?:check (?:computer|system) health|system health|how is (?:my|the) computer)$"),
    ("sleep", r"^(?:go to sleep|sleep now|stop listening until wake word)$"),
]


def parse_command(text):
    """Return {'command', 'arg'} for an allowlisted command, else None."""
    raw = (text or "").strip().lower()
    raw = re.sub(r"[.!?,]+$", "", raw).strip()
    if not raw:
        return None
    for name, pattern in _PATTERNS:
        m = re.match(pattern, raw)
        if m:
            arg = (m.group(1) or "").strip() if m.lastindex else ""
            if name == "open_app":
                if arg not in APPROVED_APPS:
                    return {"command": "open_app", "arg": arg, "unsupported_app": True}
            return {"command": name, "arg": arg}
    return None


class VoiceCommandDispatcher:
    """Dispatches allowlisted commands through callbacks.

    A command can run only if:
      - it is in the allowlist,
      - the caller's permission level allows it,
      - confirm(command, description) returns True when confirmation is required.
    """

    def __init__(self, handlers=None, *, permission="read", confirm=None, approve_apps=None):
        self.handlers = dict(handlers or {})
        self.permission = permission
        self.confirm = confirm or (lambda cmd, desc: False)
        self.approve_apps = set(approve_apps or APPROVED_APPS)

    def permission_allows(self, command):
        need = COMMANDS.get(command, (None,))[0]
        order = {"read": 0, "ui": 1, "write": 2}
        if need is None:
            return False
        return order.get(self.permission, 0) >= order.get(need, 99)

    def dispatch(self, text):
        """Return dict(handled, command, result, reason). Ordinary speech: handled False."""
        parsed = parse_command(text)
        if parsed is None:
            return {"handled": False, "is_conversation": True, "command": None}
        cmd = parsed["command"]
        if cmd not in COMMANDS:
            return {"handled": False, "is_conversation": True, "command": None}
        if not self.permission_allows(cmd):
            return {"handled": True, "command": cmd, "ok": False,
                    "reason": f"{cmd} needs {COMMANDS[cmd][0]} permission"}
        if cmd == "open_app":
            if parsed.get("unsupported_app") or parsed.get("arg") not in self.approve_apps:
                return {"handled": True, "command": cmd, "ok": False,
                        "reason": "application is not on the approved list"}
        need_confirm = COMMANDS[cmd][1]
        if need_confirm:
            desc = COMMANDS[cmd][2] + (f": {parsed['arg']}" if parsed.get("arg") else "")
            if not self.confirm(cmd, desc):
                return {"handled": True, "command": cmd, "ok": False,
                        "reason": "confirmation denied"}
        handler = self.handlers.get(cmd)
        if handler is None:
            return {"handled": True, "command": cmd, "ok": False,
                    "reason": "action is not available"}
        try:
            result = handler(parsed.get("arg", ""))
        except Exception as exc:
            return {"handled": True, "command": cmd, "ok": False, "reason": str(exc)}
        return {"handled": True, "command": cmd, "ok": True, "result": result}
