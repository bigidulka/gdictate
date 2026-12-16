"""Meeting recorder: two separate channels (me / them), live captions, full transcript.

Design:
* Capture: one ``pw-record --raw`` per channel at 16 kHz mono.  "me" follows the
  physical microphone; "them" captures the default speaker output monitor
  (``stream.capture.sink``), so Teams/Zoom/Meet/browser calls all work without
  integrations.  Audio goes straight into WAV files in the meeting folder (never
  /tmp, which is RAM on most distros).
* Live: one hidden Chrome page runs two Web Speech sessions, each bound to its
  own MediaStreamTrack (``SpeechRecognition.start(track)``), so captions keep
  the speaker split.  Chrome is launched only for the meeting and closed after.
* Final: after stop, each channel is cut into speech turns by an energy VAD and
  every turn goes to the configured OpenAI-compatible endpoint.  Turns are merged
  by time into a dialogue, and microphone echo of the other side is dropped.
"""

from __future__ import annotations

import array
import asyncio
import difflib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import wave
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

import aiohttp

from .audio import find_best_microphone, get_default_sink, get_default_source, source_names


RATE = 16000
SAMPLE_BYTES = 2
CHUNK_BYTES = RATE * SAMPLE_BYTES // 10  # 100 ms
CHANNELS = ("me", "them")
LABELS = {"me": "Я", "them": "Собеседник"}
LIVE_SOURCE = "gdictate_meeting_them"
SILENCE_WARN_SECONDS = 45.0
VOICE_LEVEL = 0.04

Emit = Callable[..., None]
FALLBACK_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "gdictate" / "meetings"


def default_meetings_dir() -> Path:
    documents = None
    if shutil.which("xdg-user-dir"):
        try:
            value = subprocess.run(["xdg-user-dir", "DOCUMENTS"], capture_output=True, text=True, timeout=2).stdout.strip()
            if value and Path(value).is_dir() and Path(value) != Path.home():
                documents = Path(value)
        except (OSError, subprocess.SubprocessError):
            pass
    return (documents or Path.home() / "Documents") / "gdictate-meetings"


def chunk_level(data: bytes) -> float:
    """Cheap level: RMS/peak over every 4th sample of a 100 ms chunk."""
    usable = len(data) - len(data) % 2
    if usable < 8:
        return 0.0
    samples = array.array("h", data[:usable])[::4]
    if sys.byteorder != "little":
        samples.byteswap()
    rms = math.sqrt(sum(s * s for s in samples) / len(samples)) / 32768.0
    peak = max(abs(s) for s in samples) / 32768.0
    return min(1.0, max(rms * 12.0, peak * 2.0))


# --------------------------------------------------------------------------- capture


class ChannelCapture:
    """Record one PipeWire stream into a WAV file and publish its level."""

    def __init__(self, name: str, path: Path, args: list[str], on_level: Callable[[str, float], None]):
        self.name = name
        self.path = path
        self.args = args
        self.on_level = on_level
        self.paused = False
        self.frames = 0
        self.last_voice = time.monotonic()
        self.restarts = 0
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._task: Optional[asyncio.Task] = None
        self._wave: Optional[wave.Wave_write] = None
        self._stopping = False

    @property
    def seconds(self) -> float:
        return self.frames / RATE

    @property
    def silent_for(self) -> float:
        return time.monotonic() - self.last_voice

    async def start(self) -> None:
        self._wave = wave.open(str(self.path), "wb")
        self._wave.setnchannels(1)
        self._wave.setsampwidth(SAMPLE_BYTES)
        self._wave.setframerate(RATE)
        os.chmod(self.path, 0o600)
        await self._spawn()
        self._task = asyncio.create_task(self._pump())

    async def _spawn(self) -> None:
        self._proc = await asyncio.create_subprocess_exec(
            "pw-record", *self.args, "--rate", str(RATE), "--channels", "1", "--format", "s16", "--raw", "-",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )

    async def _pump(self) -> None:
        pending = b""
        while not self._stopping:
            proc = self._proc
            data = await proc.stdout.read(CHUNK_BYTES) if proc and proc.stdout else b""
            if not data:
                if self._stopping:
                    break
                # Device went away (headset unplugged, sink switched): reconnect and
                # keep the timeline aligned by writing the gap as silence.
                gap_started = time.monotonic()
                self.restarts += 1
                print(f"[MEETING] {self.name} capture lost; reconnecting", file=sys.stderr, flush=True)
                await asyncio.sleep(0.5)
                try:
                    await self._spawn()
                except OSError:
                    await asyncio.sleep(2.0)
                if not self.paused:
                    self._write(b"\0" * int((time.monotonic() - gap_started) * RATE) * SAMPLE_BYTES)
                continue
            pending += data
            if len(pending) < CHUNK_BYTES:
                continue
            chunk, pending = pending[:CHUNK_BYTES], pending[CHUNK_BYTES:]
            if self.paused:
                continue
            self._write(chunk)
            level = chunk_level(chunk)
            if level >= VOICE_LEVEL:
                self.last_voice = time.monotonic()
            self.on_level(self.name, level)

    def _write(self, data: bytes) -> None:
        if self._wave and data:
            self._wave.writeframes(data)  # also patches the header: file stays valid after a crash
            self.frames += len(data) // SAMPLE_BYTES

    def pad_to(self, frames: int) -> None:
        missing = frames - self.frames
        if missing > 0:
            self._write(b"\0" * missing * SAMPLE_BYTES)

    async def stop(self) -> None:
        self._stopping = True
        proc, self._proc = self._proc, None
        if proc and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    def close(self) -> None:
        if self._wave:
            self._wave.close()
            self._wave = None


def microphone_capture_args() -> list[str]:
    best = find_best_microphone()
    if best and best.get("name"):
        return ["--target", best["name"]]
    return []


def speaker_capture_args() -> list[str]:
    # Without --target PipeWire links to the *default* sink monitor and follows
    # it when the user switches outputs (e.g. connects Bluetooth headphones).
    return ["-P", "{ stream.capture.sink = true }"]


class LiveSpeakerSource:
    """Named PulseAudio source over the speaker monitor for Chrome's device picker."""

    def __init__(self) -> None:
        self.module_id: Optional[str] = None
        self.sink: Optional[str] = None

    def ensure(self) -> bool:
        sink = get_default_sink()
        if not sink:
            return False
        if self.module_id and sink == self.sink:
            return True
        self.close()
        result = subprocess.run(
            [
                "pactl", "load-module", "module-remap-source",
                f"master={sink}.monitor", f"source_name={LIVE_SOURCE}",
                f"source_properties=device.description={LIVE_SOURCE}",
            ],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            return False
        self.module_id, self.sink = result.stdout.strip(), sink
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and LIVE_SOURCE not in source_names():
            time.sleep(0.05)
        return True

    def changed(self) -> bool:
        return bool(self.module_id) and get_default_sink() != self.sink

    def close(self) -> None:
        if self.module_id:
            subprocess.run(["pactl", "unload-module", self.module_id], capture_output=True)
        self.module_id = None
        self.sink = None


# --------------------------------------------------------------------------- post-processing


@dataclass
class Turn:
    channel: str
    start: float
    end: float
    text: str = ""
    source: str = "final"  # final | live | missing


def frame_energies(path: Path, frame_ms: int = 30) -> list[float]:
    frame = RATE * frame_ms // 1000
    energies: list[float] = []
    with wave.open(str(path), "rb") as wav:
        while True:
            data = wav.readframes(frame * 200)
            if not data:
                break
            samples = array.array("h", data[: len(data) - len(data) % 2])
            for offset in range(0, len(samples), frame):
                part = samples[offset: offset + frame: 3]
                if part:
                    energies.append(math.sqrt(sum(s * s for s in part) / len(part)))
    return energies


def speech_turns(
    energies: list[float],
    frame_ms: int = 30,
    merge_gap: float = 1.2,
    min_speech: float = 0.35,
    max_turn: float = 40.0,
) -> list[tuple[float, float]]:
    """Energy VAD with an adaptive noise floor; returns (start, end) seconds."""
    if not energies:
        return []
    ordered = sorted(energies)
    floor = ordered[int(len(ordered) * 0.05)]
    loud = ordered[min(len(ordered) - 1, int(len(ordered) * 0.9))]
    # Floor from the quietest frames, but never above a third of loud speech: a
    # channel where someone talks almost non-stop must not become "silence".
    threshold = max(120.0, min(max(floor * 3.0, 180.0), loud * 0.3))
    step = frame_ms / 1000.0
    regions: list[list[float]] = []
    for index, energy in enumerate(energies):
        if energy < threshold:
            continue
        start = index * step
        if regions and start - regions[-1][1] <= merge_gap:
            regions[-1][1] = start + step
        else:
            regions.append([start, start + step])
    turns: list[tuple[float, float]] = []
    total = len(energies) * step
    for start, end in regions:
        if end - start < min_speech:
            continue
        start, end = max(0.0, start - 0.25), min(total, end + 0.3)
        while end - start > max_turn:
            turns.append((start, start + max_turn))
            start += max_turn
        turns.append((start, end))
    return turns


def wav_slice(path: Path, start: float, end: float) -> bytes:
    with wave.open(str(path), "rb") as wav:
        wav.setpos(min(wav.getnframes(), int(start * RATE)))
        data = wav.readframes(max(0, int((end - start) * RATE)))
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(SAMPLE_BYTES)
        out.setframerate(RATE)
        out.writeframes(data)
    return buffer.getvalue()


_WORD = re.compile(r"\w+", re.UNICODE)


def _norm(text: str) -> str:
    return " ".join(_WORD.findall(text.lower()))


def drop_echo(turns: list[Turn]) -> list[Turn]:
    """Without headphones the mic hears the other side; drop those duplicates."""
    them = [t for t in turns if t.channel == "them" and t.text]
    kept = []
    for turn in turns:
        if turn.channel == "me" and turn.text:
            mine = _norm(turn.text)
            for other in them:
                if other.end < turn.start - 1.0 or other.start > turn.end + 1.0:
                    continue
                theirs = _norm(other.text)
                if not mine or not theirs:
                    continue
                matcher = difflib.SequenceMatcher(None, mine.split(), theirs.split())
                covered = sum(block.size for block in matcher.get_matching_blocks())
                if covered / max(1, len(mine.split())) >= 0.6:
                    break
            else:
                kept.append(turn)
            continue
        kept.append(turn)
    return kept


def merge_dialogue(turns: list[Turn], join_gap: float = 2.5) -> list[Turn]:
    ordered = sorted((t for t in turns if t.text.strip()), key=lambda t: t.start)
    merged: list[Turn] = []
    for turn in ordered:
        last = merged[-1] if merged else None
        if last and last.channel == turn.channel and turn.start - last.end <= join_gap:
            last.text = f"{last.text.rstrip()} {turn.text.strip()}"
            last.end = max(last.end, turn.end)
            if turn.source != "final":
                last.source = turn.source
            continue
        merged.append(Turn(turn.channel, turn.start, turn.end, turn.text.strip(), turn.source))
    return merged


def clock(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def render_markdown(title: str, duration: float, turns: list[Turn], note: str = "") -> str:
    lines = [f"# {title}", "", f"Длительность: {clock(duration)}", ""]
    if note:
        lines += [f"> {note}", ""]
    for turn in turns:
        mark = " _(лайв)_" if turn.source == "live" else ""
        lines.append(f"**[{clock(turn.start)}] {LABELS.get(turn.channel, turn.channel)}:**{mark} {turn.text}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


class Transcriber:
    def __init__(self, endpoint: str, model: str, language: str, timeout: int, api_key_env: str):
        self.endpoint = endpoint.strip()
        self.model = model or "gpt-4o-transcribe"
        self.language = language.split("-")[0]
        self.timeout = max(10, int(timeout))
        self.api_key = os.environ.get(api_key_env) if api_key_env else None
        if self.api_key is None and api_key_env:
            self.api_key = _env_file_value(api_key_env)
        parsed = urlsplit(self.endpoint)
        if self.api_key and parsed.scheme != "https" and parsed.hostname not in ("127.0.0.1", "::1", "localhost"):
            raise RuntimeError("refusing to send transcription API key over non-loopback HTTP")

    async def transcribe(self, session: aiohttp.ClientSession, audio: bytes, prompt: str = "") -> str:
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        last_error: Exception | None = None
        for attempt in range(3):
            form = aiohttp.FormData()
            form.add_field("model", self.model)
            form.add_field("language", self.language)
            form.add_field("response_format", "json")
            if prompt:
                form.add_field("prompt", prompt[-400:])
            form.add_field("file", audio, filename="turn.wav", content_type="audio/wav")
            try:
                async with session.post(self.endpoint, data=form, headers=headers, timeout=aiohttp.ClientTimeout(total=self.timeout)) as response:
                    body = await response.text()
                    if response.status == 429 or response.status >= 500:
                        raise RuntimeError(f"HTTP {response.status}")
                    if response.status >= 400:
                        raise PermissionError(f"HTTP {response.status}")
                    try:
                        return str(json.loads(body).get("text", "")).strip()
                    except ValueError:
                        return body.strip()
            except PermissionError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
                last_error = exc
                await asyncio.sleep(2.0 * (attempt + 1))
        raise RuntimeError(f"transcription failed: {last_error}")


def _env_file_value(name: str) -> Optional[str]:
    """The systemd unit loads transcriber.env; CLI runs may not have it."""
    path = Path.home() / ".config" / "gdictate" / "transcriber.env"
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and key == name:
                return value.strip().strip('"').strip("'") or None
    except OSError:
        pass
    return None


def _live_turns(meeting_dir: Path) -> list[Turn]:
    turns = []
    path = meeting_dir / "live.jsonl"
    if not path.exists():
        return turns
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("text"):
            turns.append(Turn(row["ch"], float(row.get("start", row["t"])), float(row["t"]), row["text"], "live"))
    return turns


def _live_text_between(live: list[Turn], channel: str, start: float, end: float) -> str:
    return " ".join(t.text for t in live if t.channel == channel and t.end >= start - 1 and t.start <= end + 1).strip()


async def transcribe_meeting(
    meeting_dir: Path,
    transcriber: Optional[Transcriber],
    concurrency: int = 2,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> Path:
    meta_path = meeting_dir / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    live = _live_turns(meeting_dir)
    turns: list[Turn] = []
    for channel in CHANNELS:
        wav_path = meeting_dir / f"{channel}.wav"
        if wav_path.exists():
            energies = await asyncio.to_thread(frame_energies, wav_path)
            turns += [Turn(channel, start, end) for start, end in speech_turns(energies)]
    turns.sort(key=lambda t: t.start)
    note = ""
    done = 0
    if transcriber and turns:
        semaphore = asyncio.Semaphore(max(1, int(concurrency)))
        auth_failed = False

        async with aiohttp.ClientSession() as session:
            async def run(turn: Turn) -> None:
                nonlocal done, auth_failed
                async with semaphore:
                    if not auth_failed:
                        audio = await asyncio.to_thread(wav_slice, meeting_dir / f"{turn.channel}.wav", turn.start, turn.end)
                        prompt = _live_text_between(live, turn.channel, turn.start - 30, turn.start)
                        try:
                            turn.text = await transcriber.transcribe(session, audio, prompt)
                        except PermissionError as exc:
                            auth_failed = True
                            print(f"[MEETING] transcriber rejected request: {exc}", file=sys.stderr, flush=True)
                        except RuntimeError as exc:
                            print(f"[MEETING] turn {clock(turn.start)} failed: {exc}", file=sys.stderr, flush=True)
                    if not turn.text:
                        turn.text = _live_text_between(live, turn.channel, turn.start, turn.end)
                        turn.source = "live" if turn.text else "missing"
                    done += 1
                    if on_progress:
                        on_progress(done, len(turns))

            await asyncio.gather(*(run(turn) for turn in turns))
        if auth_failed:
            note = "Финальная расшифровка недоступна (ошибка авторизации транскрайбера) — показан лайв-текст."
    else:
        turns = live
        note = "Финальная расшифровка отключена — показан лайв-текст." if not transcriber else ""
    dialogue = merge_dialogue(drop_echo(turns))
    duration = float(meta.get("duration", 0.0))
    title = f"Встреча {meta.get('started', meeting_dir.name)}"
    out = meeting_dir / "transcript.md"
    out.write_text(render_markdown(title, duration, dialogue, note), encoding="utf-8")
    (meeting_dir / "transcript.json").write_text(
        json.dumps({"meta": meta, "turns": [asdict(t) for t in dialogue]}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    return out


async def compress_audio(meeting_dir: Path, keep_wav: bool) -> None:
    if not shutil.which("ffmpeg"):
        return
    for channel in CHANNELS:
        wav_path = meeting_dir / f"{channel}.wav"
        if not wav_path.exists():
            continue
        opus = wav_path.with_suffix(".opus")
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(wav_path), "-c:a", "libopus", "-b:a", "24k",
            "-application", "voip", str(opus),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        if await proc.wait() == 0 and opus.exists() and opus.stat().st_size > 0 and not keep_wav:
            wav_path.unlink(missing_ok=True)


# --------------------------------------------------------------------------- session / controller


@dataclass
class MeetingStatus:
    state: str = "idle"  # idle | confirm | recording | paused | processing
    folder: str = ""
    elapsed: float = 0.0
    live: bool = False
    channels: dict = field(default_factory=dict)
    progress: list = field(default_factory=list)
    last_transcript: str = ""
    error: str = ""


class MeetingController:
    def __init__(self, settings, language: str, emit: Emit, live_proxy_factory=None, bubble=None):
        self.settings = settings  # AppSettings
        self.language = language
        self.emit = emit
        self.live_proxy_factory = live_proxy_factory
        self.bubble = bubble
        self.status = MeetingStatus()
        self.captures: dict[str, ChannelCapture] = {}
        self.folder: Optional[Path] = None
        self._live = None
        self._live_owned = False
        self._live_source = LiveSpeakerSource()
        self._live_file = None
        self._live_open: dict[str, float] = {}
        self._dialogue: list[dict] = []  # live finals of the current/last meeting
        self._interim: dict[str, str] = {}
        self._watch_task: Optional[asyncio.Task] = None
        self._post_task: Optional[asyncio.Task] = None
        self._confirm_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()
        self._levels = {ch: 0.0 for ch in CHANNELS}
        self._last_level_push = 0.0
        self._started_mono = 0.0
        self._paused_total = 0.0
        self._paused_at: Optional[float] = None
        if bubble:
            bubble.on_action = self._on_bubble_action

    # ---- public API -------------------------------------------------------
    @property
    def active(self) -> bool:
        return self.status.state in ("recording", "paused")

    def snapshot(self) -> dict:
        self.status.elapsed = self.elapsed()
        if self.captures:
            self.status.channels = {
                ch: {"seconds": round(c.seconds, 1), "silent_for": round(c.silent_for, 1), "restarts": c.restarts}
                for ch, c in self.captures.items()
            }
        return asdict(self.status)

    def elapsed(self) -> float:
        if not self._started_mono:
            return 0.0
        now = self._paused_at or time.monotonic()
        return max(0.0, now - self._started_mono - self._paused_total)

    async def request(self) -> None:
        """Chord/tray entry point: confirm first, second press confirms."""
        state = self.status.state
        if state == "confirm":
            await self._resolve_confirm(True)
        elif self.active:
            if self.bubble:
                self._set_state("confirm-stop")
                self.bubble.confirm("stop", "Остановить запись встречи?", "Стоп", "Продолжить")
                self._arm_confirm_timeout()
            else:
                await self.stop()
        elif state == "confirm-stop":
            await self._resolve_confirm(True)
        elif state == "idle":
            if self.settings.meeting.confirm_start and self.bubble:
                self._set_state("confirm")
                self.bubble.confirm("start", "Начать запись встречи?", "Начать", "Отмена")
                self._arm_confirm_timeout()
            else:
                await self.start()
        else:
            self.emit("meeting.busy", **self.snapshot())

    async def start(self) -> dict:
        async with self._lock:
            if self.active:
                return self.snapshot()
            if not shutil.which("pw-record"):
                raise RuntimeError("pw-record is required for meeting capture")
            base = Path(self.settings.meeting.output_dir).expanduser() if self.settings.meeting.output_dir else default_meetings_dir()
            started = datetime.now()
            self.folder = base / started.strftime("%Y-%m-%d_%H-%M-%S")
            try:
                self.folder.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                fallback = FALLBACK_DIR / started.strftime("%Y-%m-%d_%H-%M-%S")
                print(
                    f"[MEETING] cannot write {base} ({exc.strerror}); recording to {fallback.parent}. "
                    "Run `gdictate.py --install-user-assets` to allow the meetings folder in the daemon sandbox.",
                    file=sys.stderr, flush=True,
                )
                self.folder = fallback
                self.folder.mkdir(parents=True, exist_ok=True)
            os.chmod(self.folder, 0o700)
            self.status = MeetingStatus(state="recording", folder=str(self.folder))
            self._started_mono = time.monotonic()
            self._paused_total = 0.0
            self._paused_at = None
            args = {"me": microphone_capture_args(), "them": speaker_capture_args()}
            try:
                for channel in CHANNELS:
                    capture = ChannelCapture(channel, self.folder / f"{channel}.wav", args[channel], self._on_level)
                    await capture.start()
                    self.captures[channel] = capture
            except Exception as exc:
                await self._teardown_capture()
                self.status = MeetingStatus(state="idle", error=str(exc))
                raise
            self._write_meta(started=started.strftime("%Y-%m-%d %H:%M"))
            self._live_file = (self.folder / "live.jsonl").open("a", encoding="utf-8")
            self._dialogue = []
            self._interim = {}
            if self.settings.meeting.live:
                await self._start_live()
            self._watch_task = asyncio.create_task(self._watch())
            print(f"[MEETING] recording → {self.folder}", flush=True)
            self._publish()
            self.emit("meeting.started", **self.snapshot())
            return self.snapshot()

    async def pause(self) -> dict:
        if self.status.state != "recording":
            return self.snapshot()
        for capture in self.captures.values():
            capture.paused = True
        self._paused_at = time.monotonic()
        if self._live:
            await self._live.meeting_pause(True)
        self._set_state("paused")
        return self.snapshot()

    async def resume(self) -> dict:
        if self.status.state != "paused":
            return self.snapshot()
        if self._paused_at:
            self._paused_total += time.monotonic() - self._paused_at
        self._paused_at = None
        target = max(c.frames for c in self.captures.values())
        for capture in self.captures.values():
            capture.pad_to(target)  # keep both tracks on one timeline
            capture.paused = False
            capture.last_voice = time.monotonic()
        if self._live:
            await self._live.meeting_pause(False)
        self._set_state("recording")
        return self.snapshot()

    async def stop(self) -> dict:
        async with self._lock:
            if not self.active and self.status.state != "confirm-stop":
                return self.snapshot()
            duration = self.elapsed()
            if self._watch_task:
                self._watch_task.cancel()
                await asyncio.gather(self._watch_task, return_exceptions=True)
                self._watch_task = None
            await self._stop_live()
            await self._teardown_capture()
            if self._live_file:
                self._live_file.close()
                self._live_file = None
            self._write_meta(duration=round(duration, 1), ended=datetime.now().strftime("%Y-%m-%d %H:%M"))
            folder = self.folder
            self._started_mono = 0.0
            self._set_state("processing")
            self.emit("meeting.stopped", folder=str(folder), duration=duration)
            self._post_task = asyncio.create_task(self._postprocess(folder))
            return self.snapshot()

    async def close(self) -> None:
        if self.active:
            await self.stop()
        if self._post_task:
            await asyncio.gather(self._post_task, return_exceptions=True)
        if self.bubble:
            self.bubble.close()

    # ---- internals --------------------------------------------------------
    def _set_state(self, state: str) -> None:
        self.status.state = state
        self._publish()
        self.emit("meeting.state", **self.snapshot())

    def _publish(self) -> None:
        if not self.bubble:
            return
        state = self.status.state
        if state == "idle" or state.startswith("confirm"):
            return
        ok = {ch: (c.silent_for < SILENCE_WARN_SECONDS) for ch, c in self.captures.items()}
        self.bubble.state(state, self.elapsed(), ok, self.status.live, self.status.progress, self.status.folder)

    def _arm_confirm_timeout(self) -> None:
        if self._confirm_task:
            self._confirm_task.cancel()

        async def expire() -> None:
            await asyncio.sleep(10.0)
            await self._resolve_confirm(False)

        self._confirm_task = asyncio.create_task(expire())

    async def _resolve_confirm(self, accepted: bool) -> None:
        if self._confirm_task and self._confirm_task is not asyncio.current_task():
            self._confirm_task.cancel()
        self._confirm_task = None
        state = self.status.state
        if state == "confirm":
            self.status.state = "idle"
            if accepted:
                try:
                    await self.start()
                except Exception as exc:
                    self._fail(str(exc))
            elif self.bubble:
                self.bubble.hide()
        elif state == "confirm-stop":
            self.status.state = "paused" if self._paused_at else "recording"
            if accepted:
                await self.stop()
            else:
                self._publish()

    def _fail(self, error: str) -> None:
        print(f"[MEETING] {error}", file=sys.stderr, flush=True)
        self.status.error = error
        self.emit("meeting.error", error=error)
        if self.bubble:
            self.bubble.error(error)

    def _on_bubble_action(self, action: str) -> None:
        handlers = {
            "confirm": lambda: self._resolve_confirm(True),
            "cancel": lambda: self._resolve_confirm(False),
            "pause": self.pause,
            "resume": self.resume,
            "stop": self.request,
            "open": self._open_folder,
            "copy": self.copy_dialogue,
        }
        handler = handlers.get(action)
        if handler:
            asyncio.ensure_future(handler())

    async def _open_folder(self) -> None:
        target = self.folder
        if target and shutil.which("xdg-open"):
            transcript = target / "transcript.md"
            subprocess.Popen(["xdg-open", str(transcript if transcript.exists() else target)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _on_level(self, channel: str, level: float) -> None:
        self._levels[channel] = level
        now = time.monotonic()
        if now - self._last_level_push < 0.1:
            return
        self._last_level_push = now
        if self.bubble:
            self.bubble.levels(self._levels["me"], self._levels["them"])

    async def _watch(self) -> None:
        """Once a second: timer, silence warnings, speaker switch for live captions."""
        while True:
            await asyncio.sleep(1.0)
            self._publish()
            if self._live and self.status.state == "recording" and self._live_source.changed():
                if await asyncio.to_thread(self._live_source.ensure):
                    await self._live.meeting_reopen("them")

    def _write_meta(self, **values) -> None:
        if not self.folder:
            return
        path = self.folder / "meta.json"
        meta = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        meta.update(values, language=self.language, channels={"me": "Я (микрофон)", "them": "Собеседник (звук системы)"})
        path.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")

    async def _teardown_capture(self) -> None:
        captures, self.captures = self.captures, {}
        await asyncio.gather(*(c.stop() for c in captures.values()), return_exceptions=True)
        if captures:
            target = max(c.frames for c in captures.values())
            for capture in captures.values():
                capture.pad_to(target)
                capture.close()

    # ---- live captions ------------------------------------------------------
    async def _start_live(self) -> None:
        if not self.live_proxy_factory:
            return
        try:
            if not await asyncio.to_thread(self._live_source.ensure):
                raise RuntimeError("speaker monitor not found")
            self._live, self._live_owned = await self.live_proxy_factory()
            self._live.on_meeting = self._on_live
            mic = find_best_microphone() or {}
            await self._live.meeting_start(self.language, mic.get("desc", ""), LIVE_SOURCE)
            self.status.live = True
        except Exception as exc:
            print(f"[MEETING] live captions unavailable: {exc}", file=sys.stderr, flush=True)
            self.status.live = False
            await self._stop_live()

    async def _stop_live(self) -> None:
        live, self._live = self._live, None
        if live:
            try:
                await live.meeting_stop()
            except Exception:
                pass
            live.on_meeting = None
            if self._live_owned:
                await live.close()
        self._live_source.close()
        self.status.live = False

    def _on_live(self, channel: str, text: str, final: bool) -> None:
        if channel not in CHANNELS or not text.strip():
            return
        now = round(self.elapsed(), 2)
        started = self._live_open.setdefault(channel, now)
        if final:
            self._live_open.pop(channel, None)
            self._interim.pop(channel, None)
            self._dialogue.append({"ch": channel, "start": started, "t": now, "text": text.strip()})
            if self._live_file:
                self._live_file.write(json.dumps({"ch": channel, "start": started, "t": now, "text": text.strip()}, ensure_ascii=False) + "\n")
                self._live_file.flush()
        if not final:
            self._interim[channel] = text.strip()
        self.emit("meeting.live", channel=channel, text=text, final=final, t=now)
        if self.bubble:
            self.bubble.caption(channel, text, final)

    def dialogue_text(self) -> str:
        """Whole dialogue for the clipboard: final transcript once ready, else live."""
        transcript = Path(self.status.last_transcript) if self.status.last_transcript else None
        if self.status.state == "idle" and transcript and transcript.exists():
            return transcript.read_text(encoding="utf-8")
        rows = [Turn(r["ch"], r["start"], r["t"], r["text"], "live") for r in self._dialogue]
        lines = [f"[{clock(t.start)}] {LABELS.get(t.channel, t.channel)}: {t.text}" for t in merge_dialogue(rows)]
        for channel, text in self._interim.items():
            if text:
                lines.append(f"[{clock(self.elapsed())}] {LABELS.get(channel, channel)}: {text} …")
        return "\n".join(lines) + ("\n" if lines else "")

    async def copy_dialogue(self) -> dict:
        from .paste import _copy_linux

        text = self.dialogue_text()
        ok = bool(text.strip()) and await _copy_linux(text)
        if self.bubble and not ok:
            self.bubble.toast("Нечего копировать" if not text.strip() else "Не удалось скопировать")
        return {"copied": ok, "chars": len(text)}

    # ---- after the call -----------------------------------------------------
    async def _postprocess(self, folder: Path) -> None:
        transcriber = None
        cfg = self.settings.transcriber
        if self.settings.meeting.post_transcribe and cfg.endpoint:
            try:
                transcriber = Transcriber(cfg.endpoint, cfg.model, self.language, cfg.timeout_seconds, cfg.api_key_env)
            except RuntimeError as exc:
                print(f"[MEETING] {exc}", file=sys.stderr, flush=True)

        def progress(done: int, total: int) -> None:
            self.status.progress = [done, total]
            if done == total or done % 3 == 0:
                self._publish()
                self.emit("meeting.processing", done=done, total=total)

        try:
            transcript = await transcribe_meeting(folder, transcriber, self.settings.meeting.concurrency, progress)
            await compress_audio(folder, self.settings.meeting.keep_wav)
            self.status = MeetingStatus(state="idle", folder=str(folder), last_transcript=str(transcript))
            print(f"[MEETING] transcript → {transcript}", flush=True)
            self.emit("meeting.done", folder=str(folder), transcript=str(transcript))
            if self.bubble:
                self.bubble.done(str(transcript))
            notify("Расшифровка встречи готова", str(transcript))
        except Exception as exc:
            self.status = MeetingStatus(state="idle", folder=str(folder), error=str(exc))
            self._fail(f"обработка не удалась: {exc}")


def notify(title: str, body: str) -> None:
    if shutil.which("notify-send"):
        subprocess.Popen(["notify-send", "-a", "gdictate", "-i", "audio-input-microphone", title, body],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


async def reprocess(folder: Path, settings, language: str) -> Path:
    """CLI helper: rebuild transcript.md for an existing meeting folder."""
    cfg = settings.transcriber
    transcriber = Transcriber(cfg.endpoint, cfg.model, language, cfg.timeout_seconds, cfg.api_key_env) if cfg.endpoint else None
    for channel in CHANNELS:
        wav_path = folder / f"{channel}.wav"
        opus = folder / f"{channel}.opus"
        if not wav_path.exists() and opus.exists() and shutil.which("ffmpeg"):
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(opus), "-ar", str(RATE), "-ac", "1", str(wav_path)], check=True)
    try:
        return await transcribe_meeting(folder, transcriber, settings.meeting.concurrency,
                                        lambda d, t: print(f"\r[MEETING] {d}/{t}", end="", flush=True))
    finally:
        print(flush=True)
        if not settings.meeting.keep_wav:
            for channel in CHANNELS:
                if (folder / f"{channel}.opus").exists():
                    (folder / f"{channel}.wav").unlink(missing_ok=True)
