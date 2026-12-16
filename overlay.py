from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any


_DISPLAY_ENV_KEYS = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP")


def _fresh_session_display_env() -> dict[str, str]:
    """Query the systemd --user manager for current display vars.

    A long-running daemon's own os.environ is frozen at its start time, so
    DISPLAY/WAYLAND_DISPLAY/XAUTHORITY can go stale (XAUTHORITY rotates on
    Xwayland restart, e.g. after screen lock). Pulling fresh values here
    avoids spawning a doomed Qt child that can't find a display.
    """
    try:
        result = subprocess.run(
            ["systemctl", "--user", "show-environment"],
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if result.returncode != 0:
        return {}
    fresh: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep and key in _DISPLAY_ENV_KEYS and value:
            fresh[key] = value
    return fresh


class OverlayPopup:
    def __init__(self, click_through: bool = True, show_interim: bool = True, position: str = "lower-center"):
        self.click_through = click_through
        self.show_interim_enabled = show_interim
        self.position = position
        self._proc: subprocess.Popen[str] | None = None
        self._send_lock = threading.Lock()
        self._idle_timer: threading.Timer | None = None

    def _ensure_child(self) -> None:
        with self._send_lock:
            if self._proc and self._proc.poll() is None:
                return
            env = os.environ.copy()
            env.update(_fresh_session_display_env())
            # GNOME's Wayland protocol does not permit absolute popup placement.
            # XWayland supports a non-activating, precisely positioned overlay.
            if (env.get("XDG_SESSION_TYPE") == "wayland"
                    and "GNOME" in env.get("XDG_CURRENT_DESKTOP", "").upper()
                    and env.get("DISPLAY")):
                env["QT_QPA_PLATFORM"] = "xcb"
            elif env.get("XDG_SESSION_TYPE") == "wayland" and env.get("WAYLAND_DISPLAY"):
                env["QT_QPA_PLATFORM"] = "wayland"
            else:
                env.setdefault("QT_QPA_PLATFORM", "xcb")
            self._proc = subprocess.Popen(
                [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "--popup-child",
                    json.dumps(
                        {
                            "click_through": self.click_through,
                            "show_interim": self.show_interim_enabled,
                            "position": self.position,
                        },
                        ensure_ascii=False,
                    ),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                env=env,
            )

    def _send(self, payload: dict[str, Any]) -> None:
        if self._idle_timer:
            self._idle_timer.cancel()
            self._idle_timer = None
        self._ensure_child()
        if not self._proc or not self._proc.stdin:
            return
        try:
            with self._send_lock:
                self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                self._proc.stdin.flush()
        except (BrokenPipeError, OSError):
            self._proc = None

    def show_recording_start(self, label: str = "", source_name: str | None = None) -> None:
        self._send({"type": "start", "label": label})

    def show_interim(self, text: str) -> None:
        if self.show_interim_enabled:
            self._send({"type": "text", "text": text})

    def show_level(self, level: float) -> None:
        self._send({"type": "level", "level": level})

    def show_transcribing(self) -> None:
        self._send({"type": "transcribing"})

    def show_error(self, text: str) -> None:
        self._send({"type": "error", "text": text})

    def show_final(self, _text: str) -> None:
        self.hide_popup()

    def hide_popup(self) -> None:
        self._send({"type": "hide"})
        self._idle_timer = threading.Timer(8.0, self._stop_idle_child)
        self._idle_timer.daemon = True
        self._idle_timer.start()

    def _stop_idle_child(self) -> None:
        with self._send_lock:
            proc = self._proc
            self._proc = None
            if not proc:
                return
            try:
                if proc.stdin:
                    proc.stdin.write(json.dumps({"type": "quit"}) + "\n")
                    proc.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.terminate()

    def close(self) -> None:
        if self._idle_timer:
            self._idle_timer.cancel()
            self._idle_timer = None
        if not self._proc:
            return
        self._send({"type": "quit"})
        try:
            self._proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self._proc.terminate()
        self._proc = None

def _run_child(raw_config: str) -> int:
    from PyQt6.QtCore import QObject, QRect, QTimer, Qt, pyqtSignal
    from PyQt6.QtGui import QColor, QPainter, QPen
    from PyQt6.QtWidgets import QApplication, QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget

    config = json.loads(raw_config)

    class Bridge(QObject):
        message = pyqtSignal(dict)

    class Wave(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.setFixedSize(112, 22)
            self.levels = [0.0] * 13
            self.timer = QTimer(self)
            self.timer.timeout.connect(self.tick)

        def start_animation(self) -> None:
            if not self.timer.isActive():
                self.timer.start(45)

        def stop_animation(self) -> None:
            self.timer.stop()

        def tick(self) -> None:
            self.levels = [level * 0.92 for level in self.levels]
            self.update()

        def set_level(self, level: float) -> None:
            level = max(0.0, min(1.0, level))
            self.levels = [*self.levels[1:], level]
            self.update()

        def paintEvent(self, _event) -> None:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            pen = QPen(QColor(255, 255, 255, 220), 4)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            center = self.height() / 2
            x = 3
            for level in self.levels:
                h = 5 + level * (self.height() - 7)
                painter.drawLine(int(x), int(center - h / 2), int(x), int(center + h / 2))
                x += 9

    class Popup(QWidget):
        def __init__(self) -> None:
            flags = (
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
            if config.get("click_through", True):
                flags |= Qt.WindowType.WindowTransparentForInput
            if QApplication.platformName() == "xcb":
                flags |= Qt.WindowType.X11BypassWindowManagerHint
            super().__init__(None, flags)
            self.setWindowTitle("GDictate Voice Island")
            self.started = time.monotonic()
            self.visible_text = ""
            self.active = False
            self.transcribing = False

            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, bool(config.get("click_through", True)))
            self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

            outer = QVBoxLayout(self)
            outer.setContentsMargins(0, 0, 0, 0)

            card = QFrame(self)
            card.setObjectName("card")
            card.setStyleSheet(
                """
                QFrame#card {
                    background: #000000;
                    border: none;
                    border-radius: 22px;
                }
                QLabel {
                    color: rgba(255, 255, 255, 235);
                    background: transparent;
                }
                """
            )
            if config.get("position") == "top-center":
                card.setStyleSheet(card.styleSheet() + "QFrame#card { border-top-left-radius: 0px; border-top-right-radius: 0px; }")
            outer.addWidget(card)

            layout = QVBoxLayout(card)
            layout.setContentsMargins(20, 16, 20, 16)
            layout.setSpacing(14)

            top = QHBoxLayout()
            top.setSpacing(14)
            self.dot = QLabel()
            self.dot.setFixedSize(10, 10)
            self.dot.setStyleSheet("background: #ff3347; border-radius: 5px;")
            top.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignVCenter)
            self.wave = Wave()
            top.addWidget(self.wave, 0, Qt.AlignmentFlag.AlignVCenter)
            self.clock = QLabel("00:00")
            self.clock.setStyleSheet("font: 700 12px monospace; color: rgba(255,255,255,180);")
            top.addWidget(self.clock, 0, Qt.AlignmentFlag.AlignVCenter)
            self.status = QLabel("Запись")
            self.status.setStyleSheet("font: 500 12px sans-serif; color: #a1a1aa;")
            top.addWidget(self.status, 0, Qt.AlignmentFlag.AlignVCenter)
            top.addStretch(1)
            layout.addLayout(top)

            self.text = QLabel("")
            self.text.setWordWrap(True)
            self.text.setTextFormat(Qt.TextFormat.PlainText)
            self.text.setMaximumHeight(100)
            self.text.setMaximumWidth(440)
            self.text.setStyleSheet("font: 500 13px sans-serif;")
            self.text.hide()
            layout.addWidget(self.text)

            self.hint = QLabel("")
            self.hint.setStyleSheet("font: 11px sans-serif; color: #71717a;")
            self.hint.hide()
            layout.addWidget(self.hint)
            self.setFixedWidth(320)
            self.timer = QTimer(self)
            self.timer.timeout.connect(self.update_clock)

        def handle(self, payload: dict) -> None:
            kind = payload.get("type")
            if kind == "start":
                self.active = True
                self.transcribing = False
                self.started = time.monotonic()
                self.visible_text = ""
                self.text.setText(self.visible_text)
                self.text.hide()
                self.dot.setStyleSheet("background: #ff3347; border-radius: 5px;")
                self.status.setText("Запись")
                self.wave.levels = [0.0] * 13
                self.last_sound = time.monotonic()
                self.hint.hide()
                self.setFixedWidth(320)
                self.wave.show()
                self.wave.start_animation()
                self.clock.show()
                self.timer.start(200)
                self.update_clock()
                self.fit_content()
                self.show()
            elif kind == "text":
                if not self.active or self.transcribing:
                    return
                self.visible_text = str(payload.get("text") or "")
                self.text.setText(("…" + self.visible_text[-220:]) if len(self.visible_text) > 220 else self.visible_text)
                self.setFixedWidth(480 if self.visible_text else 320)
                self.text.setVisible(bool(self.visible_text))
                self.fit_content()
            elif kind == "level":
                if not self.active or self.transcribing:
                    return
                level = float(payload.get("level") or 0.0)
                if level > 0.015:
                    self.last_sound = time.monotonic()
                self.wave.set_level(level)
            elif kind == "transcribing":
                if not self.active:
                    return
                self.transcribing = True
                self.dot.setStyleSheet("background: #58a6ff; border-radius: 5px;")
                self.status.setText("Распознаю…")
                self.setFixedWidth(320)
                self.hint.hide()
                self.wave.hide()
                self.wave.stop_animation()
                self.clock.show()
                self.timer.stop()
                self.text.setText("Превращаю голос в текст")
                self.text.show()
                self.fit_content()
            elif kind == "error":
                self.active = True
                self.transcribing = False
                self.dot.setStyleSheet("background: #ffb020; border-radius: 5px;")
                self.status.setText("Ошибка")
                self.hint.hide()
                self.setFixedWidth(480)
                self.wave.hide()
                self.wave.stop_animation()
                self.clock.hide()
                self.timer.stop()
                self.text.setText(str(payload.get("text") or "Ошибка диктовки"))
                self.text.show()
                self.fit_content()
                self.show()
            elif kind == "hide":
                self.transcribing = False
                self.active = False
                self.visible_text = ""
                self.text.clear()
                self.text.hide()
                self.wave.stop_animation()
                self.timer.stop()
                self.hide()
            elif kind == "quit":
                QApplication.quit()

        def update_clock(self) -> None:
            elapsed = int(time.monotonic() - self.started)
            self.clock.setText(f"{elapsed // 60:02d}:{elapsed % 60:02d}")
            silent = time.monotonic() - self.last_sound > 4
            if silent != self.hint.isVisible():
                self.hint.setText("Не слышу звук · проверь микрофон")
                self.hint.setVisible(silent)
                self.fit_content()

        def fit_content(self) -> None:
            layout = self.layout()
            layout.invalidate()
            height = 54  # 22 px status row plus vertical padding.
            if not self.text.isHidden():
                self.text.ensurePolished()
                bounds = self.text.fontMetrics().boundingRect(
                    QRect(0, 0, self.width() - 40, 1000),
                    Qt.TextFlag.TextWordWrap, self.text.text())
                height += 14 + min(100, bounds.height())
            if not self.hint.isHidden():
                self.hint.ensurePolished()
                height += 14 + self.hint.fontMetrics().height()
            self.setFixedHeight(height)
            layout.activate()
            self.reposition()

        def reposition(self) -> None:
            screen = QApplication.primaryScreen()
            if not screen:
                return
            area = screen.availableGeometry()
            margin_bottom = 150
            pos = config.get("position", "lower-center")
            if pos == "top-center":
                x = area.x() + (area.width() - self.width()) // 2
                # Meet the bottom edge of the panel, with no bright gap.
                y = area.y()
                # Mutter may expose an unreserved XWayland workarea. GNOME's
                # standard top bar is 32 logical px; never overlap it in that case.
                if "GNOME" in os.environ.get("XDG_CURRENT_DESKTOP", "").upper():
                    y = max(y, screen.geometry().y() + 32)
            elif pos == "bottom-right":
                x = area.x() + area.width() - self.width() - 32
                y = area.y() + area.height() - self.height() - margin_bottom
            else:
                x = area.x() + (area.width() - self.width()) // 2
                y = area.y() + area.height() - self.height() - margin_bottom
            self.move(x, y)

    app = QApplication(sys.argv[:1])
    bridge = Bridge()
    popup = Popup()
    bridge.message.connect(popup.handle)

    if config.get("preview"):
        # Synthetic UI states only: no microphone, network or clipboard access.
        output = Path(config["preview_dir"]) if config.get("preview_dir") else None
        if output:
            output.mkdir(parents=True, exist_ok=True)
        def frame(name, payload):
            popup.handle(payload)
            if name == "recording":
                popup.wave.levels = [0.1, 0.3, 0.65, 0.9, 0.5, 0.2, 0.7, 1, 0.6, 0.35, 0.8, 0.4, 0.15]
                popup.wave.update()
            if output:
                def capture():
                    popup.grab().save(str(output / f"{name}.png"))
                    g = popup.geometry()
                    print(json.dumps({"state": name, "geometry": [g.x(), g.y(), g.width(), g.height()], "platform": app.platformName()}), flush=True)
                QTimer.singleShot(80, capture)
        QTimer.singleShot(0, lambda: frame("recording", {"type": "start"}))
        QTimer.singleShot(2500, lambda: frame("transcript", {"type": "text", "text": "Сделай островок под верхней панелью. Чёрный, компактный, с живой волной голоса."}))
        QTimer.singleShot(5000, lambda: frame("transcribing", {"type": "transcribing"}))
        QTimer.singleShot(7500, lambda: frame("error", {"type": "error", "text": "Не удалось распознать запись. Проверь соединение и повтори."}))
        QTimer.singleShot(10000, app.quit)
        return app.exec()

    def reader() -> None:
        for line in sys.stdin:
            try:
                bridge.message.emit(json.loads(line))
            except json.JSONDecodeError:
                continue
        bridge.message.emit({"type": "quit"})

    threading.Thread(target=reader, daemon=True).start()
    return app.exec()


if __name__ == "__main__" and "--popup-child" in sys.argv:
    idx = sys.argv.index("--popup-child")
    raise SystemExit(_run_child(sys.argv[idx + 1]))


if __name__ == "__main__" and "--preview" in sys.argv:
    os.environ.setdefault("QT_QPA_PLATFORM", "xcb" if os.environ.get("DISPLAY") else "offscreen")
    preview_dir = None
    if "--preview-dir" in sys.argv:
        preview_dir = sys.argv[sys.argv.index("--preview-dir") + 1]
    raise SystemExit(_run_child(json.dumps({"preview": True, "preview_dir": preview_dir, "position": "top-center", "click_through": True})))
