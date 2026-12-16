from __future__ import annotations

import asyncio
import ctypes
import os
import struct
import sys
import time
from pathlib import Path
from typing import Optional

from .app import Dictation
from .models import State


HOLD_START_DELAY_SECONDS = 0.12

# Linux ioctl EVIOCSMASK = _IOW('E', 0x93, struct input_mask) where
# struct input_mask { __u32 type; __u32 codes_size; __u64 codes_ptr; } (16 bytes).
_EVIOCSMASK = 0x40104593
_IN_CREATE = 0x00000100
_IN_DELETE = 0x00000200
_IN_ATTRIB = 0x00000004
_IN_NONBLOCK = 0o0004000
_IN_CLOEXEC = 0o2000000


def _apply_evdev_key_mask(device, key_codes: set[int], ecodes) -> bool:
    """Restrict an evdev fd in the kernel to only the watched EV_KEY codes.

    Without EVIOCSMASK, composite devices such as Logitech wireless receivers
    wake the daemon on every mouse motion packet (hundreds of wakeups/s), and
    normal keyboards wake it on every regular keystroke.  Masking non-key event
    types to empty and EV_KEY to only the bound key codes keeps epoll completely
    silent in idle until a bound key is actually pressed or released.
    """
    import fcntl

    fd = getattr(device, "fd", None)
    if not isinstance(fd, int) or fd < 0 or not key_codes:
        return False
    try:
        # Leave EV_SYN untouched: Linux evdev only delivers SYN_REPORT when at
        # least one unfiltered event was queued in the packet, and uses it to
        # wake readers.
        zero = (ctypes.c_uint8 * 96)()
        zero_ptr = ctypes.addressof(zero)
        for ev_name in ("EV_REL", "EV_ABS", "EV_MSC", "EV_SW", "EV_LED", "EV_SND", "EV_REP", "EV_FF"):
            ev_type = getattr(ecodes, ev_name, None)
            if isinstance(ev_type, int):
                try:
                    fcntl.ioctl(fd, _EVIOCSMASK, struct.pack("=IIQ", ev_type, len(zero), zero_ptr))
                except OSError:
                    pass

        max_code = max(key_codes)
        byte_len = max(96, (max_code // 8) + 1)
        key_mask = (ctypes.c_uint8 * byte_len)()
        for code in key_codes:
            if code >= 0:
                key_mask[code // 8] |= 1 << (code % 8)
        fcntl.ioctl(
            fd,
            _EVIOCSMASK,
            struct.pack("=IIQ", ecodes.EV_KEY, byte_len, ctypes.addressof(key_mask)),
        )
        return True
    except OSError:
        return False


class _InputDirWatcher:
    """Event-driven watcher for /dev/input hotplug via Linux inotify.

    Replaces the 1 Hz ``evdev.list_devices()`` polling loop that previously
    opened and closed every ``/dev/input/event*`` device every second (causing
    ~55-70 ms/s of kernel snd-hda/input churn even when completely idle).
    """

    def __init__(self, directory: str = "/dev/input") -> None:
        self._directory = directory
        self._fd: int = -1
        self._wd: int = -1
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._event = asyncio.Event()

    def start(self, loop: asyncio.AbstractEventLoop) -> bool:
        if os.name != "posix" or not os.path.isdir(self._directory):
            return False
        try:
            libc = ctypes.CDLL("libc.so.6", use_errno=True)
            fd = libc.inotify_init1(_IN_NONBLOCK | _IN_CLOEXEC)
            if fd < 0:
                return False
            wd = libc.inotify_add_watch(
                fd,
                self._directory.encode("utf-8"),
                _IN_CREATE | _IN_DELETE | _IN_ATTRIB,
            )
            if wd < 0:
                os.close(fd)
                return False
        except OSError:
            return False
        self._fd = fd
        self._wd = wd
        self._loop = loop
        loop.add_reader(fd, self._on_readable)
        return True

    def _on_readable(self) -> None:
        relevant = False
        while True:
            try:
                data = os.read(self._fd, 4096)
            except BlockingIOError:
                break
            except OSError:
                break
            if not data:
                break
            offset = 0
            while offset + 16 <= len(data):
                _wd, _mask, _cookie, name_len = struct.unpack_from("=iIII", data, offset)
                offset += 16
                raw_name = data[offset : offset + name_len].rstrip(b"\0")
                offset += name_len
                if raw_name.startswith(b"event"):
                    relevant = True
        if relevant:
            self._event.set()

    async def wait_change(self) -> None:
        await self._event.wait()
        self._event.clear()
        # Give udev a brief moment to finish applying input-group ACLs on a
        # freshly created /dev/input/eventN node.
        await asyncio.sleep(0.15)
        self._event.clear()

    def close(self) -> None:
        if self._fd >= 0:
            if self._loop is not None:
                try:
                    self._loop.remove_reader(self._fd)
                except Exception:
                    pass
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = -1
            self._wd = -1
            self._loop = None


def _binding_groups(binding: str, ecodes) -> list[set[int]]:
    """Parse a small, explicit hotkey grammar into evdev key groups."""
    aliases = {
        "CTRL": {ecodes.KEY_LEFTCTRL, ecodes.KEY_RIGHTCTRL},
        "CONTROL": {ecodes.KEY_LEFTCTRL, ecodes.KEY_RIGHTCTRL},
        "ALT": {ecodes.KEY_LEFTALT, ecodes.KEY_RIGHTALT},
        "SUPER": {ecodes.KEY_LEFTMETA, ecodes.KEY_RIGHTMETA},
        "SHIFT": {ecodes.KEY_LEFTSHIFT, ecodes.KEY_RIGHTSHIFT},
    }
    groups: list[set[int]] = []
    for token in (part.strip().upper().replace("-", "_") for part in binding.split("+")):
        if not token:
            continue
        if token in aliases:
            groups.append(aliases[token])
            continue
        code = getattr(ecodes, f"KEY_{token}", None)
        if not isinstance(code, int):
            raise ValueError(f"unknown evdev key '{token}'")
        groups.append({code})
    if not groups:
        raise ValueError("empty hotkey")
    return groups


def _is_pressed(groups: list[set[int]], pressed: set[int]) -> bool:
    return all(bool(group & pressed) for group in groups)


def _hold_keyboards(devices, bindings: list[list[set[int]]], ecodes):
    """Ignore mouse, power and synthetic keyboard devices."""
    keyboards = []
    for device in devices:
        if "ydotool" in device.name.lower() or "virtual" in device.name.lower():
            continue
        keys = set(device.capabilities().get(ecodes.EV_KEY, []))
        if any(all(bool(group & keys) for group in binding) for binding in bindings):
            keyboards.append(device)
    return keyboards


async def run_dual_hold_evdev_actions(
    on_start,
    on_stop,
    mic_hold: str = "F8",
    speakers_hold: str = "F9",
    on_chord=None,
    on_cancel=None,
) -> bool:
    """Hold one bind to dictate; hold both binds together to fire ``on_chord``.

    When the chord appears after one bind already started dictation, that
    dictation is cancelled (``on_cancel``) instead of being pasted.
    """
    if os.name == "nt":
        print("[WARN] evdev dual hold is Linux-only", file=sys.stderr, flush=True)
        return False

    import evdev
    from evdev import ecodes

    try:
        bindings = {
            "mic": _binding_groups(mic_hold, ecodes),
            "speakers": _binding_groups(speakers_hold, ecodes),
        }
    except ValueError as exc:
        print(f"[ERR] Invalid hold binding: {exc}", file=sys.stderr, flush=True)
        return False

    device_pressed: dict[str, set[int]] = {}
    desired_source: Optional[str] = None
    active_source: Optional[str] = None
    pending_start: Optional[asyncio.Task] = None
    reconcile_tasks: set[asyncio.Task] = set()
    lock = asyncio.Lock()
    chord_latched = False
    chord_keys = set().union(*bindings["mic"], *bindings["speakers"])

    def chord_pressed() -> bool:
        union: set[int] = set().union(*device_pressed.values()) if device_pressed else set()
        return _is_pressed(bindings["mic"], union) and _is_pressed(bindings["speakers"], union)

    def chord_released() -> bool:
        return not any(pressed & chord_keys for pressed in device_pressed.values())

    def fire_chord() -> None:
        async def run() -> None:
            try:
                await on_chord()
            except Exception as exc:
                print(f"[ERR] meeting chord failed: {exc}", file=sys.stderr, flush=True)

        task = asyncio.create_task(run())
        reconcile_tasks.add(task)
        task.add_done_callback(reconcile_tasks.discard)

    def target_source() -> Optional[str]:
        if chord_latched:
            return None
        # A hold chord must be complete on one physical keyboard. Do not combine
        # Alt from one device with arrows from another device.
        for pressed in device_pressed.values():
            if _is_pressed(bindings["mic"], pressed):
                return "mic"
            if _is_pressed(bindings["speakers"], pressed):
                return "speakers"
        return None

    async def delayed_start(source: str) -> None:
        nonlocal active_source
        try:
            await asyncio.sleep(HOLD_START_DELAY_SECONDS)
            async with lock:
                if desired_source != source or active_source:
                    return
                await on_start(source)
                active_source = source
        except asyncio.CancelledError:
            return
        except Exception as exc:
            print(f"[ERR] hotkey start failed: {exc}", file=sys.stderr, flush=True)

    async def reconcile(source: Optional[str]) -> None:
        nonlocal active_source, pending_start
        async with lock:
            if pending_start and pending_start.done():
                pending_start = None
            if source == active_source:
                return
            if active_source:
                try:
                    await (on_cancel() if chord_latched and on_cancel else on_stop())
                except Exception as exc:
                    print(f"[ERR] hotkey stop failed: {exc}", file=sys.stderr, flush=True)
                active_source = None
            if pending_start and not pending_start.done():
                pending_start.cancel()
            pending_start = None
            if source:
                pending_start = asyncio.create_task(delayed_start(source))

    def schedule_reconcile(source: Optional[str]) -> None:
        task = asyncio.create_task(reconcile(source))
        reconcile_tasks.add(task)
        task.add_done_callback(reconcile_tasks.discard)

    async def read(device) -> None:
        nonlocal desired_source, chord_latched
        path = device.path
        device_pressed[path] = set()
        _apply_evdev_key_mask(device, chord_keys, ecodes)
        try:
            async for event in device.async_read_loop():
                if event.type != ecodes.EV_KEY or event.value == 2:
                    continue
                pressed = device_pressed[path]
                if event.value == 1:
                    pressed.add(event.code)
                elif event.value == 0:
                    pressed.discard(event.code)
                if on_chord:
                    if not chord_latched and chord_pressed():
                        chord_latched = True
                        fire_chord()
                    elif chord_latched and chord_released():
                        chord_latched = False
                target = target_source()
                if target != desired_source:
                    desired_source = target
                    schedule_reconcile(target)
        except (OSError, asyncio.CancelledError):
            pass
        finally:
            try:
                device.close()
            except OSError:
                pass
            device_pressed.pop(path, None)
            target = target_source()
            if target != desired_source:
                desired_source = target
                schedule_reconcile(target)

    tasks: dict[str, asyncio.Task] = {}
    first_scan = True
    # Only rescan devices we haven't already classified as non-keyboards unless
    # /dev/input actually changes (hotplug via inotify).
    ignored_paths: set[str] = set()
    watcher = _InputDirWatcher()
    loop = asyncio.get_running_loop()
    use_inotify = watcher.start(loop)
    try:
        while True:
            devices = []
            current_paths = set(evdev.list_devices())
            ignored_paths &= current_paths
            for path in sorted(current_paths):
                if path in tasks or path in ignored_paths:
                    continue
                try:
                    devices.append(evdev.InputDevice(path))
                except OSError:
                    continue
            keyboards = _hold_keyboards(devices, list(bindings.values()), ecodes)
            keyboard_paths = {kb.path for kb in keyboards}
            for device in devices:
                if device.path not in keyboard_paths:
                    ignored_paths.add(device.path)
                    device.close()
            for keyboard in keyboards:
                tasks[keyboard.path] = asyncio.create_task(read(keyboard))
                print(f"[BIND] listening {keyboard.path}: {keyboard.name}", flush=True)
            for path, task in list(tasks.items()):
                if task.done():
                    tasks.pop(path, None)
                    try:
                        task.result()
                    except Exception:
                        pass
            if first_scan:
                first_scan = False
                if not tasks:
                    print(
                        "[WARN] No compatible keyboards found via evdev. Add user to input group and re-login for global hotkey.",
                        file=sys.stderr,
                        flush=True,
                    )
            if use_inotify:
                await watcher.wait_change()
                # Clear ignored_paths on hotplug in case a reused eventN index
                # now belongs to a newly attached keyboard.
                ignored_paths.clear()
            else:
                await asyncio.sleep(5.0)
    finally:
        watcher.close()
        if pending_start and not pending_start.done():
            pending_start.cancel()
        for task in tasks.values():
            task.cancel()
        for task in reconcile_tasks:
            task.cancel()
        await asyncio.gather(*tasks.values(), *reconcile_tasks, return_exceptions=True)


async def run_evdev(dictation: Dictation, key_combo: str) -> bool:
    if os.name == "nt":
        print("[WARN] evdev hotkeys are Linux-only", file=sys.stderr, flush=True)
        return False

    import evdev
    from evdev import ecodes

    key_map = {
        "CTRL": {ecodes.KEY_LEFTCTRL, ecodes.KEY_RIGHTCTRL},
        "ALT": {ecodes.KEY_LEFTALT, ecodes.KEY_RIGHTALT},
        "SUPER": {ecodes.KEY_LEFTMETA, ecodes.KEY_RIGHTMETA},
        "SHIFT": {ecodes.KEY_LEFTSHIFT, ecodes.KEY_RIGHTSHIFT},
    }

    grouped = {}
    for part in key_combo.upper().split("+"):
        part = part.strip()
        if part in key_map:
            grouped[part] = key_map[part]

    if not grouped:
        print("[ERR] Invalid hotkey", file=sys.stderr, flush=True)
        return False

    devices = [evdev.InputDevice(path) for path in evdev.list_devices()]
    keyboards = [device for device in devices if ecodes.EV_KEY in device.capabilities()]
    for device in devices:
        if device not in keyboards:
            device.close()
    if not keyboards:
        print(
            "[WARN] No keyboards found via evdev. Add user to input group and re-login for global hotkey.",
            file=sys.stderr,
            flush=True,
        )
        return False

    watched_codes = set().union(*grouped.values())
    print(f"[BIND] {key_combo} ({len(keyboards)} kb)\n", flush=True)
    last = 0.0
    toggling = False

    async def do_toggle() -> None:
        nonlocal toggling
        if toggling:
            return
        toggling = True
        try:
            await dictation.toggle()
        finally:
            toggling = False

    async def read(device) -> None:
        nonlocal last
        pressed = set()
        _apply_evdev_key_mask(device, watched_codes, ecodes)
        try:
            async for event in device.async_read_loop():
                if event.type != ecodes.EV_KEY:
                    continue
                if event.value == 1:
                    pressed.add(event.code)
                elif event.value == 0:
                    pressed.discard(event.code)

                ok = all(any(key in pressed for key in keys) for keys in grouped.values())
                now = time.monotonic()
                if ok and event.value == 1 and now - last > 0.3:
                    last = now
                    asyncio.ensure_future(do_toggle())
        except OSError:
            pass
        finally:
            try:
                device.close()
            except OSError:
                pass

    tasks = [asyncio.create_task(read(keyboard)) for keyboard in keyboards]
    await asyncio.gather(*tasks)
    return True


async def run_dual_hold_evdev(
    dictation: Dictation,
    mic_hold: str = "F8",
    speakers_hold: str = "F9",
) -> bool:
    async def on_start(source: str) -> None:
        await dictation.start_recording(source)

    async def on_stop() -> None:
        if dictation.state == State.RECORDING:
            await dictation.stop_recording()

    return await run_dual_hold_evdev_actions(on_start, on_stop, mic_hold, speakers_hold)


async def run_stdin_toggle(dictation: Dictation) -> None:
    if not sys.stdin.isatty():
        print("[WARN] No terminal input available. Waiting until Ctrl+C.", file=sys.stderr, flush=True)
        await asyncio.Event().wait()

    print("[BIND] Press Enter in this terminal to toggle recording. Ctrl+C exits.\n", flush=True)
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    await loop.connect_read_pipe(lambda: protocol, sys.stdin)

    while True:
        line = await reader.readline()
        if not line:
            print("[WARN] Terminal input closed. Waiting until Ctrl+C.", file=sys.stderr, flush=True)
            await asyncio.Event().wait()
        await dictation.toggle()
