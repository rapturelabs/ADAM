"""Offline voice: Piper neural TTS and Vosk speech recognition.

Preserves Ryan (ADAM) and Alan (ORACLE) defaults. Supports microphone device
selection, push-to-talk, stop-speaking/interruption and optional VAD trimming.
Continuous microphone monitoring is never enabled by default.
"""
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path

from .reliability import MicLock

VOICES = ["en_US-ryan-medium", "en_GB-alan-medium"]
DEFAULT_VOICE = {"ADAM": "en_US-ryan-medium", "ORACLE": "en_GB-alan-medium"}


def parse_arecord_devices(text):
    """Parse `arecord -l` output into [{device, label}]."""
    out = []
    for line in (text or "").splitlines():
        m = re.match(r"\s*card\s+(\d+):\s*([^\[]*)\[([^\]]*)\],\s*device\s+(\d+):\s*(.*)", line)
        if m:
            card, cname, _, dev, dname = m.groups()
            out.append({"device": f"plughw:{card},{dev}", "hw": f"hw:{card},{dev}",
                        "label": f"{cname.strip()} {dname.strip()} (card {card}, device {dev})"})
    return out


def parse_aplay_devices(text):
    """Parse `aplay -L` output into ALSA device names (lines without leading space)."""
    out = []
    for line in (text or "").splitlines():
        if not line or line[0].isspace():
            continue
        name = line.strip()
        if name and name not in out and len(name) <= 80 and not name.startswith("*"):
            out.append(name)
    return out


def trim_silence_wav(path, threshold=180, keep=0.12):
    """Optional simple voice activity trimming: remove leading/trailing near-silence.
    Pure standard library (16-bit PCM mono/stereo). Returns seconds kept."""
    path = Path(path)
    with wave.open(str(path), "rb") as w:
        params = w.getparams()
        frames = w.readframes(w.getnframes())
    if params.sampwidth != 2 or not frames:
        return 0.0
    step = params.nchannels * 2
    step = max(step, 160)  # 5 ms blocks at 16 kHz mono
    step -= step % (params.nchannels * 2)
    count = len(frames) // step
    if count <= 0:
        return 0.0
    active = []
    for i in range(count):
        block = frames[i * step:(i + 1) * step]
        samples = struct.unpack("<" + "h" * (len(block) // 2), block)
        if not samples:
            active.append(False)
            continue
        rms = (sum(s * s for s in samples) / len(samples)) ** 0.5
        active.append(rms >= threshold)
    if not any(active):
        return 0.0
    first = next(i for i, a in enumerate(active) if a)
    last = len(active) - 1 - next(i for i, a in enumerate(reversed(active)) if a)
    pad = max(0, int(keep * params.framerate / (step / (params.nchannels * 2))))
    first = max(0, first - pad)
    last = min(count - 1, last + pad)
    start = first * step
    end = min(len(frames), (last + 1) * step)
    end -= (end - start) % (params.nchannels * 2)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(params.nchannels)
        w.setsampwidth(params.sampwidth)
        w.setframerate(params.framerate)
        w.writeframes(frames[start:end])
    return (end - start) / (params.framerate * params.nchannels * 2)


class VoiceEngine:
    """Runs local voice commands. Callbacks receive (kind, value):
    'state' (idle/recording/speaking), 'transcript', 'error', 'status'."""

    def __init__(self, voice_dir, assistant="ADAM", settings=None, on_event=None):
        self.dir = Path(voice_dir)
        self.assistant = "ORACLE" if assistant == "ORACLE" else "ADAM"
        self.settings = {
            "voice": DEFAULT_VOICE[self.assistant], "speed": 1.0, "volume": 1.0, "seconds": 8,
            "auto": False, "device": "default", "speaker_device": "default",
            "push_to_talk": False, "continuous": False, "vad": False}
        if isinstance(settings, dict):
            self.settings.update({k: v for k, v in settings.items() if k in self.settings})
        self.on_event = on_event or (lambda kind, value: None)
        self.generation = 0
        self.lock = threading.Lock()
        self.process = None
        self.record_process = None
        self.recording = False
        self._tmpdir = None
        self._mic_lock = MicLock()

    # paths
    def paths(self):
        return {"py": self.dir / "venv/bin/python", "worker": self.dir / "worker.py",
                "models": self.dir / "models"}

    def available(self):
        p = self.paths()
        return p["py"].exists() and p["worker"].exists() and (p["models"] / (self.settings["voice"] + ".onnx")).exists()

    def voices_available(self):
        models = self.paths()["models"]
        return [v for v in VOICES if (models / (v + ".onnx")).exists()]

    def mic_available(self):
        return bool(shutil.which("arecord")) and (self.paths()["models"] / "vosk-model-small-en-us-0.15").exists()

    def list_devices(self):
        cmd = shutil.which("arecord")
        if not cmd:
            return []
        try:
            r = subprocess.run([cmd, "-l"], capture_output=True, text=True, timeout=4)
            return parse_arecord_devices(r.stdout)
        except Exception:
            return []

    def list_speakers(self):
        cmd = shutil.which("aplay")
        if not cmd:
            return []
        try:
            r = subprocess.run([cmd, "-L"], capture_output=True, text=True, timeout=4)
            return parse_aplay_devices(r.stdout)
        except Exception:
            return []

    def speaker_args(self):
        speaker = str(self.settings.get("speaker_device") or "default")
        if not speaker or any(ch in speaker for ch in "\r\n\x00"):
            speaker = "default"
        return ["-D", speaker]

    def _emit(self, kind, value):
        try:
            self.on_event(kind, value)
        except Exception:
            pass

    def stop(self):
        self.generation += 1
        self.recording = False
        try:
            self._mic_lock.release()
        except Exception:
            pass
        with self.lock:
            for proc in (self.process, self.record_process):
                if proc and proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except (ProcessLookupError, PermissionError, OSError):
                        try:
                            proc.terminate()
                        except OSError:
                            pass
            self.process = None
            self.record_process = None
        self._emit("state", "idle")

    def speak(self, text, preview=False, on_done=None):
        text = (text or "").strip()
        if not text:
            if on_done:
                try:
                    on_done()
                except Exception:
                    pass
            self._emit("status", "There is no text to read.")
            return False
        p = self.paths()
        if not self.available():
            self._emit("error", "Offline speech is not available. Check the voice folder and Piper models.")
            if on_done:
                try:
                    on_done()
                except Exception:
                    pass
            return False
        cmd = shutil.which("aplay")
        if not cmd:
            self._emit("error", "aplay is required for speech output.")
            if on_done:
                try:
                    on_done()
                except Exception:
                    pass
            return False
        self.stop()
        token = self.generation
        settings = dict(self.settings)
        settings_device_args = self.speaker_args()
        self._emit("state", "speaking")
        self._emit("status", "Generating natural speech...")

        def worker():
            tmpdir = tempfile.mkdtemp(prefix="adam-voice-")
            wav = str(Path(tmpdir) / "audio.wav")
            try:
                def run(args, data=None):
                    if token != self.generation:
                        raise InterruptedError()
                    proc = subprocess.Popen(args, stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
                    with self.lock:
                        self.process = proc
                    out, err = proc.communicate(data, timeout=180)
                    if proc.returncode:
                        raise RuntimeError((err or b"").decode(errors="replace")[-300:] or "Audio command failed")
                    return (out or b"").decode(errors="replace")
                run([str(p["py"]), str(p["worker"]), "speak", settings["voice"], str(1.0 / settings["speed"]),
                     str(settings["volume"]), wav], text[:10000].encode())
                if token != self.generation:
                    raise InterruptedError()
                self._emit("status", "Speaking...")
                stop_levels = threading.Event()
                threading.Thread(target=self._emit_levels, args=(wav, token, stop_levels), daemon=True).start()
                try:
                    run([cmd, "-q"] + settings_device_args + [wav])
                finally:
                    stop_levels.set()
                    self._emit("level", 0.0)
                if token == self.generation:
                    self._emit("state", "idle")
                    self._emit("status", "Voice finished." if not preview else "Voice preview finished.")
            except InterruptedError:
                self._emit("state", "idle")
                self._emit("status", "Speech stopped.")
            except Exception as exc:
                if token == self.generation:
                    self._emit("state", "idle")
                    self._emit("error", str(exc))
            finally:
                try:
                    shutil.rmtree(tmpdir, ignore_errors=True)
                except Exception:
                    pass
                if on_done is not None and token == self.generation:
                    try:
                        on_done()
                    except Exception:
                        pass
        threading.Thread(target=worker, daemon=True).start()
        return True

    def _emit_levels(self, wav, token, stop_event, interval=0.07):
        """Emit smoothed real audio envelope values (0..1) while playing."""
        try:
            with wave.open(wav, "rb") as w:
                rate = w.getframerate()
                ch = w.getnchannels()
                sw = w.getsampwidth()
                frames_per = max(1, int(rate * interval))
                env = 0.0
                while not stop_event.is_set() and token == self.generation:
                    data = w.readframes(frames_per)
                    if not data:
                        break
                    if sw == 2 and ch >= 1:
                        n = len(data) // 2
                        if n:
                            samples = struct.unpack("<" + "h" * n, data[:n * 2])
                            rms = (sum(s * s for s in samples) / n) ** 0.5 / 32768.0
                            target = min(1.0, rms * 3.2)
                            env += (target - env) * 0.45
                            self._emit("level", round(env, 3))
                    time.sleep(interval)
        except Exception:
            pass
        self._emit("level", 0.0)

    def start_recording(self):
        """Start push-to-talk recording. Call stop_recording() to finish."""
        p = self.paths()
        if not self.mic_available():
            self._emit("error", "Speech recognition is not available (arecord or Vosk model missing).")
            return False
        if self.recording:
            return True
        self.stop()
        self.stop()  # stop() increments generation; capture token after
        token = self.generation
        if not self._mic_lock.acquire():
            self._emit("error", "Microphone is in use by another assistant or process.")
            return False
        cmd = shutil.which("arecord")
        device = self.settings.get("device", "default") or "default"
        self._tmpdir = tempfile.mkdtemp(prefix="adam-mic-")
        wav = str(Path(self._tmpdir) / "mic.wav")
        self._record_wav = wav
        args = [cmd, "-q", "-D", device, "-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "wav", wav]
        try:
            proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        except OSError as exc:
            self._mic_lock.release()
            self._emit("error", str(exc))
            return False
        with self.lock:
            self.record_process = proc
        self.recording = True
        self._record_token = token
        self._emit("state", "recording")
        self._emit("status", "Recording... press Stop or the microphone button to finish.")
        # Auto-stop safety limit (seconds setting) even in push-to-talk mode.
        limit = float(self.settings.get("seconds", 8))

        def guard():
            time.sleep(max(2.0, limit))
            if self.recording and getattr(self, "_record_token", None) == token:
                self.stop_recording()
        threading.Thread(target=guard, daemon=True).start()
        return True

    def stop_recording(self, transcribe=True):
        if not self.recording:
            return False
        self.recording = False
        with self.lock:
            proc = self.record_process
            self.record_process = None
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except OSError:
                    pass
        wav = getattr(self, "_record_wav", None)
        tmpdir = self._tmpdir
        token = getattr(self, "_record_token", self.generation)
        self._emit("state", "idle")
        self._mic_lock.release()
        if not transcribe or not wav or not os.path.exists(wav):
            shutil.rmtree(tmpdir, ignore_errors=True) if tmpdir else None
            return False
        self._emit("status", "Transcribing locally...")

        def worker():
            p = self.paths()
            try:
                if token != self.generation:
                    return
                if self.settings.get("vad") and wav:
                    kept = trim_silence_wav(wav)
                    if kept and kept < 0.2:
                        self._emit("status", "No speech detected.")
                        return
                r = subprocess.run([str(p["py"]), str(p["worker"]), "mic", wav],
                                   capture_output=True, text=True, timeout=120)
                if token != self.generation:
                    return
                if r.returncode:
                    raise RuntimeError(r.stderr[-300:] or "Transcription failed")
                text = (r.stdout or "").strip()
                self._emit("transcript", text)
                self._emit("status", "Transcript ready. Review before sending." if text else "No speech detected.")
            except Exception as exc:
                if token == self.generation:
                    self._emit("error", str(exc))
            finally:
                self._emit("state", "idle")
                if tmpdir:
                    shutil.rmtree(tmpdir, ignore_errors=True)
        threading.Thread(target=worker, daemon=True).start()
        return True
