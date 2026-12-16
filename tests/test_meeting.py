from __future__ import annotations

import asyncio
import json
import math
import struct
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from gdictate_core import meeting
from gdictate_core.meeting import (
    RATE,
    Turn,
    chunk_level,
    drop_echo,
    frame_energies,
    merge_dialogue,
    render_markdown,
    speech_turns,
    transcribe_meeting,
    wav_slice,
)
from gdictate_core.settings import AppSettings


def _tone(seconds: float, amplitude: int = 8000) -> bytes:
    count = int(seconds * RATE)
    return b"".join(struct.pack("<h", int(amplitude * math.sin(i / 8.0))) for i in range(count))


def _silence(seconds: float) -> bytes:
    return b"\0\0" * int(seconds * RATE)


def _write_wav(path: Path, pcm: bytes) -> None:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(RATE)
        wav.writeframes(pcm)


class VadTests(unittest.TestCase):
    def test_turns_follow_speech_and_ignore_silence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "me.wav"
            _write_wav(path, _silence(2) + _tone(3) + _silence(4) + _tone(2) + _silence(1))
            turns = speech_turns(frame_energies(path))
        self.assertEqual(len(turns), 2)
        self.assertAlmostEqual(turns[0][0], 1.75, delta=0.2)
        self.assertAlmostEqual(turns[0][1], 5.3, delta=0.2)
        self.assertAlmostEqual(turns[1][0], 8.75, delta=0.2)

    def test_long_monologue_is_split_for_the_upload_limit(self) -> None:
        energies = [5000.0] * int(100 / 0.03)
        turns = speech_turns(energies, max_turn=40.0)
        self.assertGreaterEqual(len(turns), 3)
        self.assertTrue(all(end - start <= 40.0 + 1e-6 for start, end in turns))

    def test_silent_track_has_no_turns(self) -> None:
        self.assertEqual(speech_turns([0.0] * 1000), [])

    def test_wav_slice_is_a_valid_wav_of_requested_length(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "them.wav"
            _write_wav(path, _tone(5))
            data = wav_slice(path, 1.0, 3.5)
        with wave.open(__import__("io").BytesIO(data)) as wav:
            self.assertEqual(wav.getframerate(), RATE)
            self.assertAlmostEqual(wav.getnframes() / RATE, 2.5, delta=0.01)

    def test_chunk_level_scales_with_loudness(self) -> None:
        self.assertEqual(chunk_level(_silence(0.1)), 0.0)
        self.assertGreater(chunk_level(_tone(0.1)), chunk_level(_tone(0.1, 500)))


class DialogueTests(unittest.TestCase):
    def test_mic_echo_of_the_other_side_is_dropped(self) -> None:
        turns = [
            Turn("them", 10.0, 14.0, "Давайте обсудим бюджет на следующий квартал"),
            Turn("me", 10.3, 14.2, "давайте обсудим бюджет на следующий квартал"),
            Turn("me", 15.0, 17.0, "Да, согласен, начнём с маркетинга"),
        ]
        kept = drop_echo(turns)
        self.assertEqual([t.channel for t in kept], ["them", "me"])
        self.assertIn("маркетинга", kept[1].text)

    def test_real_overlap_with_different_words_is_kept(self) -> None:
        turns = [Turn("them", 0, 3, "как вам наше предложение"), Turn("me", 1, 3, "секунду я проверю почту")]
        self.assertEqual(len(drop_echo(turns)), 2)

    def test_merge_orders_by_time_and_joins_same_speaker(self) -> None:
        merged = merge_dialogue(
            [
                Turn("them", 5, 7, "Вопрос два"),
                Turn("me", 0, 2, "Привет"),
                Turn("me", 2.5, 4, "как дела"),
                Turn("them", 30, 31, ""),
            ]
        )
        self.assertEqual([(t.channel, t.text) for t in merged], [("me", "Привет как дела"), ("them", "Вопрос два")])

    def test_markdown_has_timestamps_and_speakers(self) -> None:
        text = render_markdown("Встреча", 65, [Turn("me", 3, 4, "Привет"), Turn("them", 61, 62, "Здравствуйте", "live")])
        self.assertIn("**[00:00:03] Я:** Привет", text)
        self.assertIn("**[00:01:01] Собеседник:** _(лайв)_ Здравствуйте", text)
        self.assertIn("Длительность: 00:01:05", text)


class FakeTranscriber:
    def __init__(self, fail: bool = False) -> None:
        self.calls = 0
        self.fail = fail

    async def transcribe(self, _session, audio: bytes, prompt: str = "") -> str:
        self.calls += 1
        if self.fail:
            raise PermissionError("HTTP 401")
        with wave.open(__import__("io").BytesIO(audio)) as wav:
            return f"фраза {wav.getnframes() // RATE}с"


class TranscribeMeetingTests(unittest.TestCase):
    def _folder(self, tmp: str) -> Path:
        folder = Path(tmp)
        _write_wav(folder / "me.wav", _tone(2) + _silence(6) + _tone(2))
        _write_wav(folder / "them.wav", _silence(3) + _tone(3) + _silence(4))
        (folder / "meta.json").write_text(json.dumps({"started": "2026-11-17 18:00", "duration": 10.0}), encoding="utf-8")
        (folder / "live.jsonl").write_text(
            json.dumps({"ch": "them", "start": 3.0, "t": 6.0, "text": "живой текст"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return folder

    def test_dialogue_is_built_from_both_channels_in_time_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = self._folder(tmp)
            fake = FakeTranscriber()
            out = asyncio.run(transcribe_meeting(folder, fake, concurrency=2))
            data = json.loads((folder / "transcript.json").read_text(encoding="utf-8"))
            text = out.read_text(encoding="utf-8")
        self.assertEqual(fake.calls, 3)
        self.assertEqual([t["channel"] for t in data["turns"]], ["me", "them", "me"])
        self.assertIn("Встреча 2026-11-17 18:00", text)

    def test_auth_failure_falls_back_to_live_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = self._folder(tmp)
            fake = FakeTranscriber(fail=True)
            out = asyncio.run(transcribe_meeting(folder, fake, concurrency=1))
            text = out.read_text(encoding="utf-8")
        self.assertEqual(fake.calls, 1)  # stops hammering a rejecting endpoint
        self.assertIn("живой текст", text)
        self.assertIn("ошибка авторизации", text)


class FakeBubble:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.on_action = None

    def __getattr__(self, name):
        return lambda *args, **kwargs: self.calls.append((name, args))


class ControllerConfirmTests(unittest.TestCase):
    def test_chord_asks_first_and_second_press_starts(self) -> None:
        async def scenario() -> list[str]:
            bubble = FakeBubble()
            controller = meeting.MeetingController(AppSettings(), "ru-RU", lambda *a, **k: None, None, bubble)
            started: list[str] = []

            async def fake_start() -> dict:
                started.append("start")
                controller.status.state = "recording"
                return {}

            controller.start = fake_start
            await controller.request()
            self.assertEqual(controller.status.state, "confirm")
            self.assertEqual(bubble.calls[0][0], "confirm")
            await controller.request()
            return started

        self.assertEqual(asyncio.run(scenario()), ["start"])

    def test_confirmation_expires_into_idle(self) -> None:
        async def scenario() -> str:
            controller = meeting.MeetingController(AppSettings(), "ru-RU", lambda *a, **k: None, None, FakeBubble())
            with mock.patch.object(meeting.asyncio, "sleep", new=_instant_sleep):
                await controller.request()
                await asyncio.gather(controller._confirm_task, return_exceptions=True)
            return controller.status.state

        self.assertEqual(asyncio.run(scenario()), "idle")


class CopyDialogueTests(unittest.TestCase):
    def _controller(self) -> meeting.MeetingController:
        controller = meeting.MeetingController(AppSettings(), "ru-RU", lambda *a, **k: None, None, FakeBubble())
        controller.status.state = "recording"
        return controller

    def test_live_dialogue_has_speakers_times_and_current_phrase(self) -> None:
        controller = self._controller()
        controller.elapsed = lambda: 65.0
        controller._dialogue = [
            {"ch": "them", "start": 1.0, "t": 3.0, "text": "Добрый день"},
            {"ch": "them", "start": 3.5, "t": 5.0, "text": "начнём с бюджета"},
            {"ch": "me", "start": 6.0, "t": 8.0, "text": "Давайте"},
        ]
        controller._interim = {"them": "первый пункт"}
        self.assertEqual(
            controller.dialogue_text(),
            "[00:00:01] Собеседник: Добрый день начнём с бюджета\n"
            "[00:00:06] Я: Давайте\n"
            "[00:01:05] Собеседник: первый пункт …\n",
        )

    def test_final_transcript_wins_after_processing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / "transcript.md"
            transcript.write_text("# Встреча\n\n**[00:00:01] Я:** финал\n", encoding="utf-8")
            controller = self._controller()
            controller._dialogue = [{"ch": "me", "start": 1.0, "t": 2.0, "text": "лайв"}]
            controller.status = meeting.MeetingStatus(state="idle", last_transcript=str(transcript))
            self.assertIn("финал", controller.dialogue_text())

    def test_copy_uses_clipboard_and_reports_empty(self) -> None:
        controller = self._controller()
        copied: list[str] = []

        async def fake_copy(text: str, primary: bool = False) -> bool:
            copied.append(text)
            return True

        with mock.patch("gdictate_core.paste._copy_linux", new=fake_copy):
            empty = asyncio.run(controller.copy_dialogue())
            controller._dialogue = [{"ch": "me", "start": 0.0, "t": 1.0, "text": "Привет"}]
            full = asyncio.run(controller.copy_dialogue())
        self.assertFalse(empty["copied"])
        self.assertEqual(controller.bubble.calls[-1], ("toast", ("Нечего копировать",)))
        self.assertTrue(full["copied"])
        self.assertEqual(copied, ["[00:00:00] Я: Привет\n"])


_real_sleep = asyncio.sleep


async def _instant_sleep(_seconds: float) -> None:
    await _real_sleep(0)


class FakeDevice:
    def __init__(self, path: str, events: list[tuple[int, int]], ecodes) -> None:
        self.path = path
        self.name = "Test Keyboard"
        self._events = events
        self._ecodes = ecodes

    def capabilities(self):
        return {self._ecodes.EV_KEY: [self._ecodes.KEY_F8, self._ecodes.KEY_F9]}

    async def async_read_loop(self):
        for code, value in self._events:
            await _real_sleep({0: 0.2, 1: 0.01, 2: 0.3}[value])
            yield SimpleNamespace(type=self._ecodes.EV_KEY, code=code, value=value)
        await _real_sleep(3600)

    def close(self) -> None:
        pass


class ChordHotkeyTests(unittest.TestCase):
    def _run(self, events) -> list[str]:
        try:
            import evdev
            from evdev import ecodes
        except ImportError:
            self.skipTest("evdev not installed")
        from gdictate_core import hotkeys

        log: list[str] = []
        resolved = [(getattr(ecodes, name), value) for name, value in events]

        async def scenario() -> None:
            async def on_start(source: str) -> None:
                log.append(f"start:{source}")

            async def on_stop() -> None:
                log.append("stop")

            async def on_cancel() -> None:
                log.append("cancel")

            async def on_chord() -> None:
                log.append("chord")

            with mock.patch.object(evdev, "list_devices", return_value=["/dev/input/fake0"]), mock.patch.object(
                evdev, "InputDevice", side_effect=lambda path: FakeDevice(path, resolved, ecodes)
            ):
                task = asyncio.create_task(
                    hotkeys.run_dual_hold_evdev_actions(on_start, on_stop, "F8", "F9", on_chord=on_chord, on_cancel=on_cancel)
                )
                await _real_sleep(1.5)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        asyncio.run(scenario())
        return log

    def test_both_keys_together_fire_chord_without_dictation(self) -> None:
        log = self._run([("KEY_F8", 1), ("KEY_F9", 1), ("KEY_F9", 0), ("KEY_F8", 0)])
        self.assertEqual(log, ["chord"])

    def test_chord_after_started_dictation_cancels_it(self) -> None:
        # F8 held long enough to start dictation, then F9 joins: no paste, chord fires.
        log = self._run([("KEY_F8", 1), ("KEY_F8", 2), ("KEY_F9", 1), ("KEY_F9", 0), ("KEY_F8", 0)])
        self.assertIn("chord", log)
        self.assertNotIn("stop", log)

    def test_single_key_still_dictates(self) -> None:
        log = self._run([("KEY_F8", 1), ("KEY_F8", 0)])
        self.assertEqual(log, ["start:mic", "stop"])


if __name__ == "__main__":
    unittest.main()
