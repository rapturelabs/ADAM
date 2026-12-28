"""Machine and model profiles for the two laptops. Shared code, separate config."""
import os
import socket

MACHINES = {
    "EDEN": {
        "key": "EDEN", "label": "Eden", "assistant": "ADAM", "os": "Fedora KDE Plasma",
        "cpu": "Intel Core i5-8265U", "cores": 4, "threads": 8, "ram_mib": 12288,
        "gpu": "Intel UHD 620", "backend": "cpu", "model": "Qwen3.5 4B UD-Q4_K_XL",
        "context_limit": 4096, "voice": "en_US-ryan-medium", "animation_profile": "balanced",
        "theme": "dark",
    },
    "RAPTURE": {
        "key": "RAPTURE", "label": "Rapture", "assistant": "ORACLE", "os": "Linux Mint Cinnamon",
        "cpu": "Intel Core 7 150U", "cores": 10, "threads": 12, "ram_mib": 16384,
        "gpu": "Intel integrated (Vulkan)", "backend": "vulkan", "model": "Qwen4 35B-A3B EQ2",
        "context_limit": 4096, "voice": "en_GB-alan-medium", "animation_profile": "smooth",
        "theme": "dark",
    },
}

MODEL_CONTEXT = {"ADAM": 4096, "ORACLE": 4096}
MODEL_LABELS = {"ADAM": "Qwen 3.5 4B (ADAM, local on Eden)", "ORACLE": "Qwen 4 35B-A3B (ORACLE, local on Rapture)"}


def detect_machine(local="ADAM"):
    host = ""
    try:
        host = socket.gethostname().lower()
    except Exception:
        pass
    if "rapture" in host:
        return MACHINES["RAPTURE"]
    if "eden" in host:
        return MACHINES["EDEN"]
    return MACHINES["RAPTURE"] if local == "ORACLE" else MACHINES["EDEN"]


def other_assistant(local):
    return "ORACLE" if local == "ADAM" else "ADAM"


def model_context(engine):
    return MODEL_CONTEXT.get(engine, 4096)
