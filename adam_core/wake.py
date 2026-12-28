"""Offline hands-free voice pipeline: wake word, VAD, state machine, follow-up.

Everything here is local. No cloud speech service is used.

Wake-word evaluation (honest status):
- openWakeWord is NOT installed here and has NO pretrained "Hey Adam" or
  "Hey Oracle" model. A pretrained unrelated wake word is never used to
  pretend to recognize these phrases. Custom models require training (see
  `wake_workflow_help` and docs/README-UPGRADE.md).
- The default implementation below matches the wake phrase against a local
  transcript stream (for example Vosk with a restricted grammar). It is
  genuinely offline, supports any configured phrase, and works with the
  existing per-laptop Vosk model. `openwakeword_available()` reports whether
  an optional adapter can be used when a custom model exists.

Audio is processed locally in short frames. Raw microphone recordings are
not kept by default: the recorder hook is expected to clean up its temp file.
"""
import importlib.util
import io
import math
import re
import struct
import threading
import time
import wave
from difflib import SequenceMatcher
from pathlib import Path

# Voice pipeline states
DISABLED = "DISABLED"
WAKE_WORD_LISTENING = "WAKE_WORD_LISTENING"
ACTIVATED = "ACTIVATED"
LISTENING = "LISTENING"
TRANSCRIBING = "TRANSCRIBING"
PROCESSING = "PROCESSING"
SPEAKING = "SPEAKING"
FOLLOW_UP_LISTENING = "FOLLOW_UP_LISTENING"
ERROR = "ERROR"
CANCELLED = "CANCELLED"
MUTED = "MUTED"
DISCONNECTED = "DISCONNECTED"

ALL_STATES = (DISABLED, WAKE_WORD_LISTENING, ACTIVATED, LISTENING, TRANSCRIBING,
              PROCESSING, SPEAKING, FOLLOW_UP_LISTENING, ERROR, CANCELLED, MUTED, DISCONNECTED)

ACTIVE_STATES = {WAKE_WORD_LISTENING, ACTIVATED, LISTENING, TRANSCRIBING, PROCESSING,
                 SPEAKING, FOLLOW_UP_LISTENING}

DEFAULT_WAKE = {"ADAM": "Hey Adam", "ORACLE": "Hey Oracle"}


def normalize_phrase(text):
    return re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower()).strip()


def default_wake_phrase(assistant):
    return DEFAULT_WAKE["ORACLE" if assistant == "ORACLE" else "ADAM"]


def wake_workflow_help(phrase="Hey Adam"):
    return (
        f"Wake phrase: “{phrase}”.\n"
        "Offline detection options evaluated:\n"
        "1. Vosk local transcript matching (default): uses the existing offline Vosk model and "
        "matches the configured phrase in speech recognition results. Works without a new model or "
        "internet connection. Accuracy depends on the small English Vosk model.\n"
        "2. openWakeWord (optional, not installed): there is no official pretrained model for "
        "“Hey Adam” or “Hey Oracle”. A custom model must be trained from positive samples of the "
        "phrase and negative speech. The app never substitutes an unrelated pretrained wake word. "
        "Place a trained model under voice/models/ and install openwakeword in the voice venv to "
        "enable the adapter.\n"
        "3. Push-to-talk and the Mic button always remain available as fallbacks."
    )


def openwakeword_available(voice_dir=None):
    """Return a capability dict for the optional openWakeWord adapter."""
    installed = importlib.util.find_spec("openwakeword") is not None
    models = []
    if voice_dir:
        mdir = Path(voice_dir) / "models"
        if mdir.exists():
            models = [p.name for p in mdir.glob("*.onnx") if "wake" in p.name.lower()
                      or "adam" in p.name.lower() or "oracle" in p.name.lower()]
    return {"installed": installed, "custom_models": models,
            "ready": bool(installed and models),
            "note": "Custom wake-word model training is required for Hey Adam / Hey Oracle."}


def evaluate_wake_backends(voice_dir=None):
    return {
        "vosk_transcript_matcher": {"available": True, "offline": True,
                                    "supports_configured_phrase": True},
        "openwakeword": openwakeword_available(voice_dir),
        "custom_training_required": True,
        "pretrained_unrelated_word_used": False,
    }


class WakeWordMatcher:
    """Match a configured wake phrase in local transcript text.

    sensitivity 0.0..1.0: higher accepts more variation. Exact token match is
    always accepted. A small number of extra/filler words or small spelling
    differences are accepted near the top of the range. Returns (matched, phrase, score).
    """

    FILLERS = {"hey", "hi", "ok", "okay", "hello"}

    def __init__(self, phrase, sensitivity=0.5):
        self.phrase = normalize_phrase(phrase)
        self.tokens = self.phrase.split()
        self.sensitivity = max(0.0, min(1.0, float(sensitivity)))

    def match(self, transcript):
        norm = " " + normalize_phrase(transcript) + " "
        if not self.phrase or not norm.strip():
            return False, "", 0.0
        if " " + self.phrase + " " in norm:
            return True, self.phrase, 1.0
        words = norm.split()
        if not words or not self.tokens:
            return False, "", 0.0
        max_fuzzy = 0.018 + self.sensitivity * 0.155  # 0.018..0.173 distance budget
        for i in range(len(words)):
            best = 0.0
            for j in range(i + 1, min(len(words), i + len(self.tokens) + 3) + 1):
                candidate = " ".join(words[i:j])
                ratio = SequenceMatcher(None, self.phrase, candidate).ratio()
                # Penalize extra words but allow optional greeting/filler near the phrase.
                extra = len(candidate.split()) - len(self.tokens)
                if extra > 0:
                    ratio -= 0.04 * min(extra, 3)
                if ratio > best:
                    best = ratio
            # Accept if the normalized edit distance is inside the sensitivity budget.
            dist = 1.0 - best
            if best >= 0.55 and dist <= max_fuzzy:
                return True, best, round(best, 3)
        return False, "", 0.0


class VadSegmenter:
    """Energy-based voice activity detection with automatic end-of-speech.

    Frames are 20 ms of 16-bit mono PCM at 16 kHz. Threshold is normalized
    RMS 0..1 (microphone sensitivity maps to it). No audio is invented: silent
    frames never mark speech as active.
    """

    def __init__(self, threshold=0.03, min_speech_ms=180, end_silence_ms=700, max_ms=15000,
                 preroll_ms=200, frame_ms=20):
        self.threshold = max(0.001, float(threshold))
        self.min_speech_ms = int(min_speech_ms)
        self.end_silence_ms = int(end_silence_ms)
        self.max_ms = int(max_ms)
        self.frame_ms = int(frame_ms)

    def rms(self, frame):
        if len(frame) < 2:
            return 0.0
        n = len(frame) // 2
        samples = struct.unpack("<" + "h" * n, frame[:n * 2])
        return math.sqrt(sum(s * s for s in samples) / max(1, n)) / 32768.0

    @classmethod
    def from_sensitivity(cls, sensitivity=.5, **kw):
        sens = max(0.0, min(1.0, float(sensitivity)))
        # high sensitivity -> low threshold
        return cls(threshold=0.09 * (1.0 - sens) + 0.008, **kw)

    def process_pcm(self, pcm, frame_bytes=None):
        """Process raw PCM; return dict(speech_started, speech_ended, speech_ms, max_reached, frames)."""
        frame_bytes = frame_bytes or (16000 * 2 * self.frame_ms // 1000)
        events = {"speech_started": False, "speech_ended": False, "speech_ms": 0,
                  "max_reached": False, "active_frames": 0, "total_frames": 0,
                  "max_rms": 0.0, "timeline": []}
        speech_run = 0
        silence_run = 0
        started = False
        total_ms = 0
        for offset in range(0, len(pcm) - frame_bytes + 1, frame_bytes):
            frame = pcm[offset:offset + frame_bytes]
            level = self.rms(frame)
            events["total_frames"] += 1
            events["max_rms"] = max(events["max_rms"], round(level, 4))
            active = level >= self.threshold
            events["timeline"].append(active)
            total_ms += self.frame_ms
            if active:
                events["active_frames"] += 1
                events["speech_ms"] += self.frame_ms
                silence_run = 0
                if not started:
                    speech_run += self.frame_ms
                    if speech_run >= self.min_speech_ms:
                        started = True
                        events["speech_started"] = True
                else:
                    speech_run = max(speech_run, self.frame_ms)
            else:
                speech_run = 0 if not started else speech_run
                if started:
                    silence_run += self.frame_ms
                    if silence_run >= self.end_silence_ms:
                        events["speech_ended"] = True
                        break
            if total_ms >= self.max_ms:
                events["max_reached"] = True
                events["speech_ended"] = started
                break
        if started and not events["speech_ended"]:
            events["speech_ended"] = True
        return events

    def analyze_wav(self, path):
        """Analyze a WAV file with real PCM data. Returns events + segment bounds."""
        with wave.open(str(path), "rb") as w:
            if w.getsampwidth() != 2:
                raise ValueError("Only 16-bit PCM WAV is supported.")
            rate = w.getframerate()
            channels = w.getnchannels()
            frames = w.readframes(w.getnframes())
        pcm = frames
        if channels > 1:
            samples = struct.unpack("<" + "h" * (len(frames) // 2), frames)
            mono = [sum(samples[i:i + channels]) // channels for i in range(0, len(samples), channels)]
            pcm = struct.pack("<" + "h" * len(mono), *mono)
        if rate != 16000:
            # Resample by simple nearest-neighbor only for analysis consistency.
            n_in = len(pcm) // 2
            samples = struct.unpack("<" + "h" * n_in, pcm)
            n_out = max(1, int(n_in * 16000 / rate))
            res = [samples[min(n_in - 1, int(i * rate / 16000))] for i in range(n_out)]
            pcm = struct.pack("<" + "h" * len(res), *res)
        return self.process_pcm(pcm)


class PlaybackGate:
    """Prevent the assistant's own speech from triggering its microphone.

    While TTS is playing, microphone input is suppressed unless a real echo
    cancellation backend reports itself verified. We never advertise
    simultaneous interruption during speech because no verified AEC is
    available here. Push-to-talk and explicit cancel still work.
    """

    def __init__(self, echo_cancellation_verified=False):
        self.echo_cancellation_verified = bool(echo_cancellation_verified)
        self.speaking = False
        self.suppressed_count = 0

    def begin_speech(self):
        self.speaking = True

    def end_speech(self):
        self.speaking = False

    def allow_microphone(self):
        if self.speaking and not self.echo_cancellation_verified:
            self.suppressed_count += 1
            return False
        return True


def clean_for_speech(text):
    """Remove hidden reasoning, code, tables and Markdown syntax before TTS.

    Code blocks are never read aloud. Incomplete Markdown markers are removed
    so the listener does not hear punctuation noise.
    """
    text = str(text or "")
    # Hidden reasoning blocks if a model or import included them in visible text.
    text = re.sub(r"<(think|thinking|reasoning|analysis)>.*?</\1>", " ", text, flags=re.S | re.I)
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"```.*$", " ", text, flags=re.S)  # unfinished code fence
    lines = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            lines.append("")
            continue
        if s.startswith("|") and s.endswith("|"):
            continue  # table rows
        s = re.sub(r"^#{1,6}\s*", "", s)
        s = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", s)
        s = re.sub(r"^>\s*", "", s)
        s = re.sub(r"^\s*[-*_]{3,}\s*$", "", s)
        s = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", s)
        s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
        s = re.sub(r"`([^`]*)`", r"\1", s)
        s = re.sub(r"(\*\*|__)(.*?)\1", r"\2", s)
        s = re.sub(r"(\*|_)(.*?)\1", r"\2", s)
        s = re.sub(r"<[^>]+>", " ", s)
        lines.append(s)
    cleaned = re.sub(r"[ \t]+", " ", "\n".join(lines)).strip()
    return cleaned


def split_sentences(text, max_len=220, clean=True):
    """Split a response into speakable sentences for sentence-based TTS."""
    text = clean_for_speech(text) if clean else str(text or "").strip()
    if not text:
        return []
    parts = re.split(r"(?<=[.!?])\s+|\n{2,}|\n(?=[A-Z0-9])", text)
    out = []
    for part in parts:
        part = " ".join(part.split())
        if not part or not re.search(r"[A-Za-z0-9]", part):
            continue
        while len(part) > max_len:
            cut = part.rfind(" ", 0, max_len)
            cut = cut if cut > 40 else max_len
            out.append(part[:cut].strip())
            part = part[cut:].strip()
        if part:
            out.append(part)
    return out


class SpeechStreamer:
    """Sentence-by-sentence speech queue with optional incremental feed.

    ``speak(sentence, done)`` is called one sentence at a time; call ``done()``
    (from any thread or synchronously) when playback of that sentence ends.
    ``push(delta)`` accepts streamed text, holds incomplete Markdown fences and
    flushes complete sentences. ``finish()`` flushes the remaining tail.
    Hidden reasoning and fenced code are never spoken.
    """

    def __init__(self, speak, on_done=None, cancel_hook=None):
        self.speak = speak
        self.on_done = on_done
        self.cancel_hook = cancel_hook
        self._pending = ""
        self._in_fence = False
        self._queue = []
        self._speaking = False
        self._done = False
        self._cancelled = False
        self._lock = threading.RLock()

    def push(self, delta):
        with self._lock:
            if self._cancelled or self._done:
                return
            self._pending += str(delta or "")
            self._extract(final=False)

    def finish(self):
        with self._lock:
            if self._cancelled or self._done:
                return
            self._extract(final=True)
            self._done = True
            if not self._speaking and not self._queue:
                self._finish()
                return
            if not self._speaking:
                self._next()

    def start(self, text):
        self.push(text)
        self.finish()

    def cancel(self):
        with self._lock:
            self._cancelled = True
            self._queue = []
            self._pending = ""
            self._in_fence = False
        if self.cancel_hook:
            try:
                self.cancel_hook()
            except Exception:
                pass
        return True

    def cancelled(self):
        return self._cancelled

    def _extract(self, final=False):
        while True:
            if self._in_fence:
                idx = self._pending.find("```")
                if idx < 0:
                    if final:
                        self._pending = ""
                        self._in_fence = False
                    return
                self._pending = self._pending[idx + 3:]
                if self._pending.startswith("\r\n"):
                    self._pending = self._pending[2:]
                elif self._pending.startswith("\n"):
                    self._pending = self._pending[1:]
                self._in_fence = False
                continue
            idx = self._pending.find("```")
            if idx >= 0:
                before = self._pending[:idx]
                self._pending = self._pending[idx + 3:]
                self._in_fence = True
                self._emit_text(before)
                continue
            if final:
                self._emit_text(self._pending)
                self._pending = ""
                return
            # Hold the final 3 chars so a fence opener split across chunks is not spoken.
            safe_len = max(0, len(self._pending) - 3)
            safe = self._pending[:safe_len]
            matches = list(re.finditer(r"(?<=[.!?])\s+|\n{2,}", safe))
            if matches:
                cut = matches[-1].end()
                self._emit_text(self._pending[:cut])
                self._pending = self._pending[cut:]
            return

    def _emit_text(self, text):
        if not text:
            return
        for s in split_sentences(text):
            self._queue.append(s)
        if self._queue and not self._speaking:
            self._next()

    def _next(self):
        with self._lock:
            if self._cancelled:
                return
            if not self._queue:
                self._speaking = False
                if self._done:
                    self._finish()
                return
            sentence = self._queue.pop(0)
            self._speaking = True
        state = {"done": False}

        def sentence_done():
            with self._lock:
                if state["done"] or self._cancelled:
                    return
                state["done"] = True
            self._next()

        try:
            res = self.speak(sentence, sentence_done)
            if res is False:
                sentence_done()
        except Exception:
            sentence_done()

    def _finish(self):
        if self._cancelled:
            return
        self._cancelled = True
        if self.on_done:
            try:
                self.on_done()
            except Exception:
                pass


def evaluate_calibration(phrase, ambient_rms=0.0, speech_rms=0.0, transcripts=None,
                         current_sensitivity=0.5):
    """Evaluate one guided human microphone calibration sample.

    This is a single-sample check, not a claim of overall wake-word accuracy.
    """
    ambient = max(0.0, float(ambient_rms or 0.0))
    speech = max(0.0, float(speech_rms or 0.0))
    transcripts = [str(t or "") for t in (transcripts or [])]
    matcher = WakeWordMatcher(phrase, current_sensitivity)
    results = []
    for t in transcripts:
        hit, score, ratio = matcher.match(t)
        results.append({"transcript": t, "matched": bool(hit), "score": score, "ratio": ratio})
    # Pick a VAD threshold between room noise and measured speech level.
    if speech > 0:
        target = max(0.006, min(0.08, max(ambient * 2.2, speech * 0.22), speech * 0.45))
    else:
        target = max(0.006, min(0.08, max(0.01, ambient * 2.5)))
    sensitivity = 1.0 - ((target - 0.008) / 0.09)
    sensitivity = round(max(0.0, min(1.0, sensitivity)), 2)
    matched_count = sum(1 for r in results if r["matched"])
    tested = bool(transcripts)
    passed = bool(tested and matched_count >= 1 and (speech <= 0 or speech > ambient * 1.35))
    notes = []
    if not tested:
        notes.append("No microphone transcript was available. No wake accuracy is claimed.")
    elif matched_count == 0:
        notes.append("The local Vosk transcript did not match the phrase. Check the microphone, try a quieter room, or say the phrase again.")
    if speech and ambient and speech <= ambient * 1.35:
        notes.append("Speech is not clearly louder than background noise. Lower the room noise or pick another microphone.")
    notes.append("This checks one sample. It does not measure false activations or overall accuracy.")
    return {"phrase": phrase, "ambient_rms": round(ambient, 4), "speech_rms": round(speech, 4),
            "recommended_vad_threshold": round(target, 4),
            "recommended_mic_sensitivity": sensitivity,
            "current_sensitivity": float(current_sensitivity), "transcripts": results,
            "matched": matched_count, "tested": tested, "passed": passed, "notes": notes}


class VoicePipeline:
    """Hands-free state machine with injectable audio hooks.

    Speech output can be streamed sentence by sentence through SpeechStreamer.

    Hooks (all optional):
      recorder.start() -> bool, recorder.stop() -> wav path or None,
      recorder.cancel(), transcriber(path) -> text,
      submit(text) -> str response (or dict {'text': ...}),
      speak(text, on_done) -> None; call on_done() when playback finishes,
      commands: VoiceCommandDispatcher,
      on_state(state, detail), clock().
    All real audio work stays in the hooks/workers; Tk is never touched here.
    """

    def __init__(self, assistant="ADAM", voice_settings=None, *, recorder=None, transcriber=None,
                 submit=None, speak=None, commands=None, on_state=None, on_event=None,
                 clock=time.monotonic, echo_cancellation_verified=False):
        self.assistant = "ORACLE" if assistant == "ORACLE" else "ADAM"
        v = dict(voice_settings or {})
        self.enabled = bool(v.get("hands_free", False))
        self.wake_phrase = str(v.get("wake_phrase") or default_wake_phrase(self.assistant))
        self.wake_sensitivity = float(v.get("wake_sensitivity", 0.5))
        self.follow_up = bool(v.get("follow_up", True))
        self.follow_up_timeout = float(v.get("follow_up_timeout", 8) or 8)
        self.max_seconds = float(v.get("max_record_seconds", v.get("seconds", 12)) or 12)
        self.ack_enabled = bool(v.get("acknowledge", True))
        self.ack_text = str(v.get("acknowledge_text") or f"Yes, {self.assistant.lower()} here.")
        self.sounds = bool(v.get("activation_sounds", False))
        self.matcher = WakeWordMatcher(self.wake_phrase, self.wake_sensitivity)
        self.vad = VadSegmenter.from_sensitivity(v.get("mic_sensitivity", 0.5),
                                                 max_ms=int(self.max_seconds * 1000))
        self.gate = PlaybackGate(echo_cancellation_verified)
        self._ack_pending = False
        self._pending_submit = False
        self.recorder = recorder
        self.transcriber = transcriber
        self.submit = submit
        self.speak = speak
        self.commands = commands
        self.on_state = on_state
        self.on_event = on_event
        self.clock = clock
        self.state = DISABLED if not self.enabled else WAKE_WORD_LISTENING
        self.muted = False
        self.sleeping = not self.enabled
        self.last_transcript = ""
        self.last_response = ""
        self.history = []
        self.metrics = {"false_activations": 0, "missed_activations": 0, "wake_hits": 0,
                        "suppressed_mic_events": 0}
        self._lock = threading.RLock()
        self._follow_started = None
        self._cancel_event = threading.Event()
        self._closed = False
        self._worker = None
        self._listening = False

    # ------------------------------------------------------------ state utils
    def _set_state(self, state, detail=""):
        if state not in ALL_STATES:
            state = ERROR
        with self._lock:
            self.state = state
        self._emit("state", state, detail)
        if self.on_state:
            try:
                self.on_state(state, detail)
            except Exception:
                pass

    def _emit(self, kind, *values):
        if self.on_event:
            try:
                self.on_event(kind, values[0] if len(values) == 1 else values)
            except Exception:
                pass

    def status(self):
        return {"state": self.state, "enabled": self.enabled, "muted": self.muted,
                "sleeping": self.sleeping, "wake_phrase": self.wake_phrase,
                "follow_up": self.follow_up, "metrics": dict(self.metrics),
                "playback_suppressed": self.gate.suppressed_count,
                "echo_cancellation_verified": self.gate.echo_cancellation_verified}

    def reconfigure(self, voice_settings):
        """Apply new voice settings without losing the current pipeline."""
        v = dict(voice_settings or {})
        self.enabled = bool(v.get("hands_free", False))
        self.wake_phrase = str(v.get("wake_phrase") or default_wake_phrase(self.assistant))
        self.wake_sensitivity = float(v.get("wake_sensitivity", 0.5))
        self.follow_up = bool(v.get("follow_up", True))
        self.follow_up_timeout = float(v.get("follow_up_timeout", 8) or 8)
        self.max_seconds = float(v.get("max_record_seconds", v.get("seconds", 12)) or 12)
        self.ack_enabled = bool(v.get("acknowledge", True))
        self.ack_text = str(v.get("acknowledge_text") or f"Yes, {self.assistant.lower()} here.")
        self.sounds = bool(v.get("activation_sounds", False))
        self.matcher = WakeWordMatcher(self.wake_phrase, self.wake_sensitivity)
        self.vad = VadSegmenter.from_sensitivity(v.get("mic_sensitivity", 0.5),
                                                 max_ms=int(self.max_seconds * 1000))
        if not self.enabled and not self.muted:
            self.sleeping = True
            self._set_state(DISABLED, "Hands-free off")
        elif self.enabled and self.state in (DISABLED, WAKE_WORD_LISTENING) and not self.muted:
            self.sleeping = False
            self._set_state(WAKE_WORD_LISTENING, "Waiting for wake phrase")

    # ------------------------------------------------------------ mute / sleep
    def mute(self):
        with self._lock:
            self.muted = True
        self._stop_recording(cancel=True)
        self._set_state(MUTED, "Microphone muted")

    def unmute(self):
        with self._lock:
            self.muted = False
        if self.enabled:
            self.sleeping = False
            self._set_state(WAKE_WORD_LISTENING, "Waiting for wake phrase")
        else:
            self.sleeping = True
            self._set_state(DISABLED, "Hands-free off")

    def sleep(self):
        with self._lock:
            self.sleeping = True
        self._stop_recording(cancel=True)
        self._set_state(WAKE_WORD_LISTENING if self.enabled and not self.muted else
                        (MUTED if self.muted else DISABLED), "Sleeping until wake phrase")

    def wake(self):
        if not self.enabled or self.muted:
            return False
        with self._lock:
            self.sleeping = False
        self._set_state(WAKE_WORD_LISTENING, "Waiting for wake phrase")
        return True

    def disconnect(self):
        self._emit("error", "Engine connection lost during voice interaction")
        self._set_state(DISCONNECTED, "Engine disconnected")

    def fail(self, message):
        self._emit("error", str(message))
        self._set_state(ERROR, str(message))

    # ----------------------------------------------------------- wake handling
    def feed_transcript(self, text):
        """Feed a local transcript segment (usually a wake-word recognizer result)."""
        if not self.enabled or self._closed:
            return {"accepted": False, "reason": "disabled"}
        if self.muted:
            return {"accepted": False, "reason": "muted"}
        if not self.gate.allow_microphone():
            self.metrics["suppressed_mic_events"] += 1
            return {"accepted": False, "reason": "playback_suppressed"}
        if self.state == SPEAKING:
            # Self-speech must never re-activate the assistant.
            self.metrics["suppressed_mic_events"] += 1
            return {"accepted": False, "reason": "speaking"}
        if self.sleeping:
            hit, score, ratio = self.matcher.match(text)
            if not hit:
                return {"accepted": False, "reason": "asleep"}
            self.sleeping = False
        hit, score, ratio = self.matcher.match(text)
        if self.state in (WAKE_WORD_LISTENING, DISABLED, FOLLOW_UP_LISTENING, ERROR, CANCELLED):
            if not hit:
                if self.state == FOLLOW_UP_LISTENING:
                    # In follow-up mode ordinary speech is accepted without the wake phrase.
                    rest = (text or "").strip()
                    if rest:
                        return self.handle_user_speech(rest)
                if wake_like(text, self.wake_phrase):
                    self.metrics["missed_activations"] += 1
                return {"accepted": False, "reason": "no_wake_phrase"}
            self.metrics["wake_hits"] += 1
            rest = self._strip_wake(text)
            self.activate()
            if rest:
                return self.handle_user_speech(rest)
            return {"accepted": True, "reason": "wake"}
        # Already active/listening: treat as user speech
        return self.handle_user_speech(text)

    def _strip_wake(self, text):
        norm = normalize_phrase(text)
        phrase = normalize_phrase(self.wake_phrase)
        idx = norm.find(phrase)
        if idx >= 0:
            remainder = norm[idx + len(phrase):].strip(" ,.")
            return remainder
        # fuzzy strip: remove approximate phrase tokens
        return ""

    def activate(self):
        """Wake phrase was detected. Acknowledge and begin listening."""
        if self.muted or not self.enabled:
            return False
        self.metrics["wake_hits"] += 1 if self.state != ACTIVATED else 0
        self._set_state(ACTIVATED, f"Wake phrase detected: {self.wake_phrase}")
        self._emit("activation", self.ack_text if self.ack_enabled else "")
        if self.sounds:
            self._emit("sound", "activate")
        if self.ack_enabled and self.speak:
            # Ack playback also suppresses the mic so the ack cannot retrigger wake.
            self.gate.begin_speech()
            state = {"done": False}
            def ack_done():
                with self._lock:
                    if state["done"]:
                        return
                    state["done"] = True
                self.gate.end_speech()
                if not self._closed and not self.muted:
                    self.begin_listening()
            self._ack_pending = True
            try:
                self.speak(self.ack_text, ack_done)
            except TypeError:
                try:
                    self.speak(self.ack_text)
                finally:
                    self._ack_pending = False
                    ack_done()
            except Exception:
                self._ack_pending = False
                self.gate.end_speech()
                self.fail("Acknowledgement playback failed")
                return False
            if self._closed:
                return False
            # If the speaker hook is synchronous, ack_done already started listening.
            if state["done"]:
                self._ack_pending = False
        else:
            self._ack_pending = False
            self.begin_listening()
        return True

    # --------------------------------------------------------- listening cycle
    def begin_listening(self, follow_up=False):
        if self.muted or not self.enabled:
            return False
        with self._lock:
            self._listening = True
        self._cancel_event.clear()
        if follow_up:
            self._set_state(FOLLOW_UP_LISTENING, "Follow-up window open")
            self._emit("follow_up_started", self.follow_up_timeout)
        else:
            self._set_state(LISTENING, "Listening for speech")
        self._emit("mic", "active")
        if self.recorder and hasattr(self.recorder, "start"):
            try:
                ok = self.recorder.start()
                if ok is False:
                    self.fail("Microphone is not available")
                    return False
            except Exception as exc:
                self.fail(str(exc))
                return False
        return True

    def _stop_recording(self, cancel=False):
        with self._lock:
            self._listening = False
        self._emit("mic", "inactive")
        if self.recorder:
            try:
                if cancel and hasattr(self.recorder, "cancel"):
                    self.recorder.cancel()
                elif hasattr(self.recorder, "stop"):
                    return self.recorder.stop()
            except Exception:
                pass
        return None

    def finish_listening(self, wav_path=None):
        """End of speech (VAD silence or max duration). Transcribe and submit."""
        if not self.enabled or self.muted:
            return False
        if wav_path is None:
            wav_path = self._stop_recording(cancel=False)
        else:
            self._stop_recording(cancel=False)
        self._set_state(TRANSCRIBING, "Transcribing locally")
        self._emit("sound", "end")
        cancel = self._cancel_event
        def worker():
            try:
                if not self.transcriber:
                    raise RuntimeError("Speech transcription is not available")
                text = self.transcriber(wav_path)
                if cancel.is_set() or self._closed:
                    return
                if not (text or "").strip():
                    self._emit("status", "No speech detected.")
                    self.after_turn(empty=True)
                    return
                self._continue_with_transcript(text)
            except Exception as exc:
                if not cancel.is_set():
                    self.fail(str(exc))
            finally:
                # Raw recordings are not kept by default.
                if wav_path:
                    try:
                        Path(wav_path).unlink(missing_ok=True)
                    except OSError:
                        pass
        self._worker = threading.Thread(target=worker, name="voice-transcribe", daemon=True)
        self._worker.start()
        return True

    def _continue_with_transcript(self, text):
        """Handle transcription result from the worker thread."""
        result = self.handle_user_speech(text)
        return result

    def handle_user_speech(self, text):
        """Process recognized user speech: command or conversation."""
        text = (text or "").strip()
        if not text:
            self.after_turn(empty=True)
            return {"accepted": False, "reason": "empty"}
        self.last_transcript = text
        self.history.append({"role": "user", "content": text, "time": self.clock()})
        if self.commands is not None:
            try:
                cmd = self.commands.dispatch(text)
            except Exception as exc:
                cmd = {"handled": False, "error": str(exc)}
            if cmd.get("handled"):
                self._emit("command", cmd)
                if cmd.get("ok"):
                    # Some commands change pipeline state through callbacks.
                    if self.state in (LISTENING, TRANSCRIBING, FOLLOW_UP_LISTENING, ACTIVATED):
                        if not cmd.get("stay_active"):
                            self.after_turn()
                    self._emit("status", f"Command: {cmd.get('command')}")
                else:
                    self._emit("status", "Command not run: " + cmd.get("reason", "denied"))
                    self.after_turn()
                return {"accepted": True, "command": cmd, "handled_by_command": True}
        if not self.submit:
            self.fail("No response engine is connected")
            return {"accepted": False, "reason": "no_submit"}
        self._set_state(PROCESSING, f"Processing: {text[:60]}")
        self._pending_submit = False
        try:
            response = self.submit(text)
        except Exception as exc:
            self.fail(str(exc))
            return {"accepted": False, "reason": "submit_failed"}
        if response is None:
            # Asynchronous submit: the app will call deliver_response() later.
            self._pending_submit = True
            return {"accepted": True, "text": text, "pending": True}
        return self._finish_response(response, text)

    def deliver_response(self, response):
        """Deliver an asynchronous answer for the current spoken request."""
        if not self._pending_submit or self.state != PROCESSING:
            return False
        self._pending_submit = False
        response = response.get("text", "") if isinstance(response, dict) else (response or "")
        self._finish_response(response, self.last_transcript)
        return True

    def _finish_response(self, response, user_text=""):
        if isinstance(response, dict):
            response = response.get("text", "")
        response = (response or "").strip()
        self.last_response = response
        self.history.append({"role": "assistant", "content": response, "time": self.clock()})
        if response:
            self.speak_response(response)
        else:
            self.after_turn(empty=True)
        return {"accepted": True, "text": user_text, "response": response}

    def speak_response(self, text):
        self._set_state(SPEAKING, "Speaking the answer")
        self.gate.begin_speech()
        self._emit("speak_start", text)
        if not self.speak:
            self.on_speech_done()
            return
        state = {"done": False}
        def done():
            with self._lock:
                if state["done"]:
                    return
                state["done"] = True
            self.on_speech_done()
        self._current_speech_done = done
        try:
            self.speak(text, done)
        except TypeError:
            try:
                self.speak(text)
            finally:
                done()
        except Exception as exc:
            self.gate.end_speech()
            self.fail(str(exc))

    def on_speech_done(self):
        """Called when playback actually finishes."""
        if self._closed:
            return
        self.gate.end_speech()
        self._current_speech_done = None
        self._emit("speak_done", None)
        self.after_turn()

    def after_turn(self, empty=False):
        if self._closed or self.muted:
            return
        if not self.enabled:
            self._set_state(DISABLED, "Hands-free off")
            return
        if empty and not self.follow_up:
            self._set_state(WAKE_WORD_LISTENING, "Waiting for wake phrase")
            return
        if self.follow_up and not empty:
            self._follow_started = self.clock()
            self.begin_listening(follow_up=True)
        else:
            self._set_state(WAKE_WORD_LISTENING, "Waiting for wake phrase")

    def follow_up_expired(self):
        """Call when the follow-up timeout elapses without speech."""
        if self.state != FOLLOW_UP_LISTENING:
            return False
        self._stop_recording(cancel=True)
        self._follow_started = None
        self._set_state(WAKE_WORD_LISTENING, "Follow-up timed out")
        return True

    def follow_up_remaining(self):
        if self._follow_started is None:
            return 0.0
        return max(0.0, self.follow_up_timeout - (self.clock() - self._follow_started))

    def cancel(self):
        """Cancel the current turn (explicit user action)."""
        self._cancel_event.set()
        self._stop_recording(cancel=True)
        self.gate.end_speech()
        self._set_state(CANCELLED, "Voice interaction cancelled")
        if self.enabled and not self.muted:
            self._set_state(WAKE_WORD_LISTENING, "Waiting for wake phrase")
        elif self.muted:
            self._set_state(MUTED, "Microphone muted")
        return True

    def interrupt_speech(self):
        """Stop speaking. Simultaneous wake during speech is not advertised."""
        if self.state == SPEAKING:
            self.gate.end_speech()
            self._emit("stop_speaking", None)
            self.cancel()
            return True
        return False

    def shutdown(self):
        self._closed = True
        self._cancel_event.set()
        self._stop_recording(cancel=True)
        self.gate.end_speech()
        self._emit("stop_speaking", None)
        self._set_state(DISABLED, "Voice pipeline stopped")


def wake_like(text, phrase):
    """True when text sounds close to the wake phrase (for missed-activation metric)."""
    norm = normalize_phrase(text)
    phrase = normalize_phrase(phrase)
    if not norm or not phrase:
        return False
    first = phrase.split()[0] if phrase.split() else phrase
    return first in norm.split() and SequenceMatcher(None, phrase, norm).ratio() >= 0.45


def pcm_tone(duration_ms=400, freq=440, rate=16000, amplitude=9000):
    n = int(rate * duration_ms / 1000)
    return b"".join(struct.pack("<h", int(amplitude * math.sin(2 * math.pi * freq * i / rate)))
                    for i in range(n))


def pcm_silence(duration_ms=500, rate=16000):
    return b"\x00\x00" * int(rate * duration_ms / 1000)


def write_pcm_wav(path, pcm, rate=16000):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return str(path)
