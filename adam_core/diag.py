"""Diagnostic logging for the desktop application (local rotating text log)."""
import logging
import logging.handlers
import sys
import threading
from pathlib import Path

_configured = False


def setup_logger(folder, enabled=True, name="adam_oracle"):
    global _configured
    logger = logging.getLogger(name)
    if _configured:
        return logger
    logger.setLevel(logging.DEBUG if enabled else logging.INFO)
    try:
        logdir = Path(folder) / "logs"
        logdir.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            logdir / "app-v3.log", maxBytes=512_000, backupCount=2, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
    except Exception:
        logger.addHandler(logging.NullHandler())
    _configured = True
    return logger


def log_path(folder):
    return Path(folder) / "logs" / "app-v3.log"


def tail_log(folder, lines=200):
    p = log_path(folder)
    if not p.exists():
        return "No diagnostic log yet."
    try:
        data = p.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(data[-lines:]) or "Log is empty."
    except OSError as exc:
        return f"Cannot read log: {exc}"


def install_excepthook(logger, thread_name="main"):
    """Log uncaught exceptions from threads instead of dying silently."""
    previous = threading.excepthook

    def hook(args):
        try:
            logger.error("Uncaught exception in thread %s: %s", args.thread.name if args.thread else "?",
                         args.exc_value)
        except Exception:
            pass
        previous(args)

    threading.excepthook = hook
