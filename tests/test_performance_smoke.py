from __future__ import annotations

import asyncio
import os
import select
import tempfile
import time
import unittest
from pathlib import Path

from gdictate_core.hotkeys import _InputDirWatcher, _apply_evdev_key_mask
from gdictate_core.preflight import preflight_report
from gdictate_core.settings import default_settings, settings_schema, settings_snapshot


class PerformanceSmokeTests(unittest.TestCase):
    def test_settings_hot_path_is_fast(self) -> None:
        start = time.perf_counter()
        for _ in range(250):
            default_settings()
            settings_schema()
        elapsed = time.perf_counter() - start

        self.assertLess(elapsed, 0.75)

    def test_settings_snapshot_is_fast(self) -> None:
        start = time.perf_counter()
        for _ in range(50):
            settings_snapshot()
        elapsed = time.perf_counter() - start

        self.assertLess(elapsed, 0.75)

    def test_preflight_stays_interactive(self) -> None:
        start = time.perf_counter()
        report = preflight_report()
        elapsed = time.perf_counter() - start

        self.assertTrue(report.checks)
        self.assertLess(elapsed, 5.0)

    def test_input_dir_watcher_wakes_on_event_node_only(self) -> None:
        if os.name != "posix":
            self.skipTest("inotify is Linux-only")

        async def scenario() -> bool:
            with tempfile.TemporaryDirectory() as tmp:
                watcher = _InputDirWatcher(tmp)
                loop = asyncio.get_running_loop()
                if not watcher.start(loop):
                    self.skipTest("inotify unavailable")
                try:
                    # Non-event file should not trigger wait_change
                    (Path(tmp) / "mice").write_text("", encoding="utf-8")
                    with self.assertRaises(asyncio.TimeoutError):
                        await asyncio.wait_for(watcher.wait_change(), timeout=0.08)

                    # event* file must trigger immediately
                    waiter = asyncio.create_task(watcher.wait_change())
                    await asyncio.sleep(0.02)
                    (Path(tmp) / "event99").write_text("", encoding="utf-8")
                    await asyncio.wait_for(waiter, timeout=1.0)
                    return True
                finally:
                    watcher.close()

        self.assertTrue(asyncio.run(scenario()))

    def test_evdev_key_mask_blocks_unrelated_events_in_kernel(self) -> None:
        if os.name != "posix" or not os.access("/dev/uinput", os.W_OK):
            self.skipTest("writable /dev/uinput required")
        try:
            import evdev
            from evdev import ecodes
        except ImportError:
            self.skipTest("evdev not installed")

        cap = {
            ecodes.EV_KEY: [ecodes.KEY_A, ecodes.KEY_F8, ecodes.KEY_F9, ecodes.BTN_LEFT],
            ecodes.EV_REL: [ecodes.REL_X, ecodes.REL_Y],
        }
        ui = evdev.UInput(cap, name="gdictate-mask-unittest")
        dev = None
        try:
            time.sleep(0.08)
            for path in evdev.list_devices():
                cand = evdev.InputDevice(path)
                if cand.name == "gdictate-mask-unittest":
                    dev = cand
                    break
                cand.close()
            self.assertIsNotNone(dev)
            dev.grab()
            applied = _apply_evdev_key_mask(dev, {ecodes.KEY_F8, ecodes.KEY_F9}, ecodes)
            self.assertTrue(applied)

            # Unwatched motion + key must produce zero wakeups on fd.
            ui.write(ecodes.EV_REL, ecodes.REL_X, 12)
            ui.syn()
            ui.write(ecodes.EV_KEY, ecodes.KEY_A, 1)
            ui.syn()
            ui.write(ecodes.EV_KEY, ecodes.KEY_A, 0)
            ui.syn()
            r, _, _ = select.select([dev.fd], [], [], 0.08)
            self.assertFalse(r, "unwatched mouse/key events leaked past EVIOCSMASK")

            # Watched key must wake immediately.
            ui.write(ecodes.EV_KEY, ecodes.KEY_F8, 1)
            ui.syn()
            ui.write(ecodes.EV_KEY, ecodes.KEY_F8, 0)
            ui.syn()
            r, _, _ = select.select([dev.fd], [], [], 0.2)
            self.assertTrue(r, "watched KEY_F8 did not wake fd")
            key_events = [(e.code, e.value) for e in dev.read() if e.type == ecodes.EV_KEY]
            self.assertEqual(key_events, [(ecodes.KEY_F8, 1), (ecodes.KEY_F8, 0)])
        finally:
            if dev is not None:
                try:
                    dev.ungrab()
                except OSError:
                    pass
                dev.close()
            ui.close()


if __name__ == "__main__":
    unittest.main()
