"""Floating meeting bubble: a small always-on-top circle with two channel meters.

The daemon talks to a separate PyQt6 process over stdin/stdout JSON lines, so Qt
is loaded only while a meeting is on screen and the daemon stays tiny.

Collapsed: 64 px circle; left arc = "me" level, right arc = "them" level, the
centre shows the timer, the rim turns orange when a channel has been silent too
long (mute/wrong device).  Click to expand: captions, pause/resume, stop.
Drag to move; position is remembered.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Callable, Optional

POSITION_FILE = Path.home() / ".config" / "gdictate" / "bubble.json"


def _display_env() -> dict[str, str]:
    env = os.environ.copy()
    try:
        out = subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True, text=True, timeout=2).stdout
        for line in out.splitlines():
            key, sep, value = line.partition("=")
            if sep and key in ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP") and value:
                env[key] = value
    except (OSError, subprocess.SubprocessError):
        pass
    # Wayland forbids clients from positioning themselves or staying on top;
    # XWayland allows both, which is what a floating widget needs.
    env["QT_QPA_PLATFORM"] = "xcb" if env.get("DISPLAY") else "wayland"
    return env


class MeetingBubble:
    """Daemon-side handle; spawns the Qt child on first use."""

    def __init__(self) -> None:
        self.on_action: Optional[Callable[[str], None]] = None
        self._proc: Optional[subprocess.Popen[str]] = None
        self._lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def _ensure(self) -> None:
        if self._proc and self._proc.poll() is None:
            return
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            pass
        self._proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--child"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            env=_display_env(),
        )
        threading.Thread(target=self._read_actions, args=(self._proc,), daemon=True).start()

    def _read_actions(self, proc: subprocess.Popen[str]) -> None:
        for line in proc.stdout or []:
            try:
                action = json.loads(line).get("action", "")
            except ValueError:
                continue
            if action and self.on_action and self._loop:
                self._loop.call_soon_threadsafe(self.on_action, action)

    def _send(self, payload: dict) -> None:
        with self._lock:
            self._ensure()
            if not self._proc or not self._proc.stdin:
                return
            try:
                self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                self._proc.stdin.flush()
            except (BrokenPipeError, OSError):
                self._proc = None

    def confirm(self, kind: str, text: str, yes: str, no: str) -> None:
        self._send({"type": "confirm", "kind": kind, "text": text, "yes": yes, "no": no})

    def state(self, state: str, elapsed: float, ok: dict, live: bool, progress: list, folder: str) -> None:
        self._send({"type": "state", "state": state, "elapsed": elapsed, "ok": ok, "live": live, "progress": progress})

    def levels(self, me: float, them: float) -> None:
        if self._proc and self._proc.poll() is None:
            self._send({"type": "level", "me": me, "them": them})

    def caption(self, channel: str, text: str, final: bool) -> None:
        if self._proc and self._proc.poll() is None:
            self._send({"type": "caption", "ch": channel, "text": text, "final": final})

    def toast(self, text: str) -> None:
        if self._proc and self._proc.poll() is None:
            self._send({"type": "toast", "text": text})

    def error(self, text: str) -> None:
        self._send({"type": "error", "text": text})

    def done(self, transcript: str) -> None:
        self._send({"type": "done", "path": transcript})

    def hide(self) -> None:
        if self._proc and self._proc.poll() is None:
            self._send({"type": "quit"})

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if not proc or proc.poll() is not None:
            return
        try:
            if proc.stdin:
                proc.stdin.write('{"type": "quit"}\n')
                proc.stdin.flush()
            proc.wait(timeout=1)
        except (BrokenPipeError, OSError, subprocess.TimeoutExpired):
            proc.terminate()


# --------------------------------------------------------------------------- Qt child


def _run_child() -> int:  # pragma: no cover - UI process
    from PyQt6.QtCore import QObject, QPoint, QRectF, Qt, QTimer, pyqtSignal
    from PyQt6.QtGui import QColor, QFont, QPainter, QPen
    from PyQt6.QtWidgets import QApplication, QHBoxLayout, QLabel, QPushButton, QTextBrowser, QVBoxLayout, QWidget
    import html as _html
    import time as _time

    GREEN, BLUE, ORANGE, RED, GREY = "#3ddc84", "#4aa3ff", "#ff9f1a", "#ff4d5e", "#8a8f98"

    def emit(action: str) -> None:
        sys.stdout.write(json.dumps({"action": action}) + "\n")
        sys.stdout.flush()

    class Bridge(QObject):
        message = pyqtSignal(dict)

    class Dial(QWidget):
        clicked = pyqtSignal()

        def __init__(self, owner: "Bubble") -> None:
            super().__init__(owner)
            self.owner = owner
            self.setFixedSize(64, 64)
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self._press: Optional[QPoint] = None
            self._moved = False

        def paintEvent(self, _event) -> None:
            o = self.owner
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(22, 24, 30, 235))
            p.drawEllipse(QRectF(2, 2, 60, 60))
            rect = QRectF(6, 6, 52, 52)
            for channel, start in (("me", 100), ("them", -80)):
                ok = o.ok.get(channel, True)
                base = QColor(GREEN if channel == "me" else BLUE) if ok else QColor(ORANGE)
                if o.mode == "paused":
                    base = QColor(GREY)
                track = QColor(base)
                track.setAlpha(60)
                pen = QPen(track, 5)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                p.setPen(pen)
                p.drawArc(rect, start * 16, 160 * 16)
                level = max(0.08, min(1.0, o.level.get(channel, 0.0)))
                base.setAlpha(int(110 + 145 * level))
                pen = QPen(base, 5)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                p.setPen(pen)
                span = int(160 * level)
                p.drawArc(rect, (start + (160 - span) // 2) * 16, span * 16)
            p.setPen(QColor("white"))
            if o.mode in ("recording", "paused"):
                dot = QColor(RED if o.mode == "recording" and o.blink else (GREY if o.mode == "paused" else "#a33"))
                p.setBrush(dot)
                p.setPen(Qt.PenStyle.NoPen)
                p.drawEllipse(QRectF(28.5, 14, 7, 7))
                p.setPen(QColor("white"))
                p.setFont(QFont("Sans", 9, QFont.Weight.DemiBold))
                p.drawText(QRectF(0, 26, 64, 18), Qt.AlignmentFlag.AlignCenter, o.clock())
                if o.mode == "paused":
                    p.setFont(QFont("Sans", 7))
                    p.drawText(QRectF(0, 40, 64, 12), Qt.AlignmentFlag.AlignCenter, "пауза")
            elif o.mode == "processing":
                p.setFont(QFont("Sans", 8, QFont.Weight.DemiBold))
                done, total = (o.progress + [0, 0])[:2]
                text = f"{int(100 * done / total)}%" if total else "…"
                p.drawText(QRectF(0, 0, 64, 64), Qt.AlignmentFlag.AlignCenter, text)
            elif o.mode == "done":
                p.setFont(QFont("Sans", 18))
                p.drawText(QRectF(0, 0, 64, 64), Qt.AlignmentFlag.AlignCenter, "✓")
            else:
                p.setFont(QFont("Sans", 16))
                p.drawText(QRectF(0, 0, 64, 64), Qt.AlignmentFlag.AlignCenter, "●")

        def mousePressEvent(self, event) -> None:
            self._press = event.globalPosition().toPoint()
            self._origin = self.owner.pos()
            self._moved = False

        def mouseMoveEvent(self, event) -> None:
            if self._press is None:
                return
            delta = event.globalPosition().toPoint() - self._press
            if delta.manhattanLength() > 4:
                self._moved = True
            if self._moved:
                self.owner.move(self._origin + delta)

        def mouseReleaseEvent(self, _event) -> None:
            if self._moved:
                self.owner.save_position()
            else:
                self.clicked.emit()
            self._press = None

    class Bubble(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
                | Qt.WindowType.WindowDoesNotAcceptFocus
                | Qt.WindowType.X11BypassWindowManagerHint
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            self.mode = "idle"
            self.elapsed = 0.0
            self.ok: dict = {}
            self.level = {"me": 0.0, "them": 0.0}
            self.progress: list = []
            self.blink = True
            self.expanded = False
            self.confirm_kind = ""
            self.lines: list[tuple[str, str]] = []  # (channel, final text)
            self.interim = {"me": "", "them": ""}
            self.last_caption = 0.0

            root = QHBoxLayout(self)
            root.setContentsMargins(0, 0, 0, 0)
            root.setSpacing(6)
            self.dial = Dial(self)
            self.dial.clicked.connect(self.toggle_expanded)
            root.addWidget(self.dial, 0, Qt.AlignmentFlag.AlignTop)

            # Collapsed: one line with the latest words, coloured by speaker.
            self.ticker = QLabel("")
            self.ticker.setFixedSize(280, 34)
            self.ticker.setTextFormat(Qt.TextFormat.RichText)
            self.ticker.setStyleSheet(
                "QLabel{background:rgba(22,24,30,225);border-radius:12px;padding:0 12px;color:#e8eaed;font-size:12px;}"
            )
            self.ticker.mousePressEvent = lambda _event: self.toggle_expanded()
            root.addWidget(self.ticker, 0, Qt.AlignmentFlag.AlignVCenter)
            self.ticker.hide()

            self.panel = QWidget(self)
            self.panel.setObjectName("panel")
            self.panel.setStyleSheet(
                "#panel{background:rgba(22,24,30,235);border-radius:14px;}"
                "QLabel{color:#e8eaed;font-size:12px;}"
                "QPushButton{color:white;background:#2d3139;border:none;border-radius:9px;padding:5px 10px;font-size:12px;}"
                "QPushButton:hover{background:#3a3f49;}"
                "QPushButton#primary{background:#e5484d;} QPushButton#primary:hover{background:#f05a5f;}"
            )
            col = QVBoxLayout(self.panel)
            col.setContentsMargins(12, 9, 12, 9)
            col.setSpacing(6)
            self.title = QLabel("")
            self.title.setStyleSheet("font-weight:600;font-size:13px;")
            col.addWidget(self.title)
            self.view = QTextBrowser()
            self.view.setFixedSize(340, 170)
            self.view.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self.view.setStyleSheet(
                "QTextBrowser{background:rgba(255,255,255,0.04);border:none;border-radius:8px;color:#e8eaed;font-size:12px;padding:4px;}"
                "QScrollBar:vertical{width:6px;background:transparent;}"
                "QScrollBar::handle:vertical{background:#4a4f59;border-radius:3px;}"
            )
            col.addWidget(self.view)
            buttons = QHBoxLayout()
            buttons.setSpacing(6)
            self.btn_a = QPushButton("")
            self.btn_b = QPushButton("")
            self.btn_c = QPushButton("")
            self.btn_d = QPushButton("")
            for button in (self.btn_a, self.btn_b, self.btn_d, self.btn_c):
                button.setCursor(Qt.CursorShape.PointingHandCursor)
                button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                buttons.addWidget(button)
            buttons.addStretch(1)
            col.addLayout(buttons)
            self.btn_a.clicked.connect(lambda: self.press("a"))
            self.btn_b.clicked.connect(lambda: self.press("b"))
            self.btn_c.clicked.connect(lambda: self.press("c"))
            self.btn_d.clicked.connect(self.copy)
            root.addWidget(self.panel, 0, Qt.AlignmentFlag.AlignTop)
            self.panel.hide()

            self.blinker = QTimer(self)
            self.blinker.timeout.connect(self.tick)
            self.blinker.start(500)
            self.done_timer = QTimer(self)
            self.done_timer.setSingleShot(True)
            self.done_timer.timeout.connect(QApplication.instance().quit)
            self.restore_position()

        # -- layout / position
        def restore_position(self) -> None:
            screen = QApplication.primaryScreen().availableGeometry()
            x, y = screen.right() - 90, screen.top() + 120
            try:
                saved = json.loads(POSITION_FILE.read_text(encoding="utf-8"))
                x, y = int(saved["x"]), int(saved["y"])
            except (OSError, ValueError, KeyError, TypeError):
                pass
            x = min(max(screen.left(), x), screen.right() - 64)
            y = min(max(screen.top(), y), screen.bottom() - 64)
            self.move(x, y)

        def save_position(self) -> None:
            try:
                POSITION_FILE.parent.mkdir(parents=True, exist_ok=True)
                POSITION_FILE.write_text(json.dumps({"x": self.x(), "y": self.y()}), encoding="utf-8")
            except OSError:
                pass

        def toggle_expanded(self) -> None:
            if self.mode == "done":
                emit("open")
                return
            if self.confirm_kind:
                return
            self.expanded = not self.expanded
            self.refresh()

        def clock(self) -> str:
            s = int(self.elapsed)
            return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60:02d}:{s % 60:02d}"

        def tick(self) -> None:
            self.blink = not self.blink
            if self.mode == "recording":
                self.elapsed += 0.5
            self.level = {k: v * 0.6 for k, v in self.level.items()}
            if self.ticker.isVisible() and _time.monotonic() - self.last_caption > 10:
                self.ticker.hide()
                self.adjustSize()
            self.dial.update()
            if self.expanded and self.mode in ("recording", "paused"):
                self.title.setText(self.status_line())

        def status_line(self) -> str:
            parts = []
            for channel, name in (("me", "Я"), ("them", "Они")):
                parts.append(f"{name} {'✓' if self.ok.get(channel, True) else '⚠ тишина'}")
            state = "Пауза" if self.mode == "paused" else "Запись"
            return f"{state} {self.clock()} · " + " · ".join(parts)

        def refresh(self) -> None:
            show_panel = bool(self.confirm_kind) or self.expanded or self.mode in ("error", "done")
            for button in (self.btn_a, self.btn_b, self.btn_c, self.btn_d):
                button.hide()
                button.setObjectName("")
            self.view.setVisible(False)
            self.btn_d.setText("Копировать")
            if show_panel:
                self.ticker.hide()
            if self.confirm_kind:
                self.btn_a.setText(self.confirm_yes)
                self.btn_a.setObjectName("primary")
                self.btn_b.setText(self.confirm_no)
                self.btn_a.show()
                self.btn_b.show()
            elif self.mode in ("recording", "paused"):
                self.title.setText(self.status_line())
                self.btn_a.setText("⏸ Пауза" if self.mode == "recording" else "▶ Продолжить")
                self.btn_b.setText("⏹ Стоп")
                self.btn_b.setObjectName("primary")
                self.btn_c.setText("Свернуть")
                for button in (self.btn_a, self.btn_b, self.btn_d, self.btn_c):
                    button.show()
                self.view.setVisible(True)
                self.render_view(force_bottom=True)
            elif self.mode == "processing":
                done, total = (self.progress + [0, 0])[:2]
                self.title.setText(f"Расшифровка… {done}/{total}" if total else "Расшифровка…")
                self.btn_c.setText("Свернуть")
                self.btn_c.show()
                if self.lines:
                    self.btn_d.show()
                    self.view.setVisible(True)
                    self.render_view(force_bottom=True)
            elif self.mode == "done":
                self.btn_a.setText("Открыть")
                self.btn_a.setObjectName("primary")
                self.btn_a.show()
                self.btn_d.show()
            for button in (self.btn_a, self.btn_b, self.btn_c, self.btn_d):
                button.style().unpolish(button)
                button.style().polish(button)
            self.panel.setVisible(show_panel)
            self.adjustSize()
            self.dial.update()

        def press(self, which: str) -> None:
            if self.confirm_kind:
                emit("confirm" if which == "a" else "cancel")
                self.confirm_kind = ""
                self.refresh()
                return
            if self.mode == "done":
                emit("open")
                return
            if self.mode in ("recording", "paused"):
                if which == "a":
                    emit("pause" if self.mode == "recording" else "resume")
                elif which == "b":
                    emit("stop")
                else:
                    self.expanded = False
                    self.refresh()
            else:
                self.expanded = False
                self.refresh()

        # -- transcript
        def copy(self) -> None:
            emit("copy")
            self.btn_d.setText("Скопировано ✓")
            QTimer.singleShot(1500, lambda: self.btn_d.setText("Копировать"))

        def render_view(self, force_bottom: bool = False) -> None:
            if self.view.isHidden():
                return
            bar = self.view.verticalScrollBar()
            at_bottom = force_bottom or bar.value() >= bar.maximum() - 4
            colors = {"me": GREEN, "them": BLUE}
            names = {"me": "Я", "them": "Они"}
            rows = []
            last = None
            for ch, text in self.lines[-150:]:
                if ch == last and rows:
                    rows[-1] += " " + _html.escape(text)
                else:
                    rows.append(f'<b style="color:{colors[ch]}">{names[ch]}:</b> {_html.escape(text)}')
                last = ch
            for ch in ("me", "them"):
                if self.interim[ch]:
                    rows.append(
                        f'<b style="color:{colors[ch]}">{names[ch]}:</b> '
                        f'<i style="color:#9aa0a6">{_html.escape(self.interim[ch])}</i>'
                    )
            self.view.setHtml("<br>".join(rows) or '<span style="color:#8a8f98">Пока тихо…</span>')
            if at_bottom:
                bar.setValue(bar.maximum())

        def show_ticker(self, ch: str) -> None:
            if self.expanded or self.confirm_kind or self.mode not in ("recording", "paused"):
                return
            color = GREEN if ch == "me" else BLUE
            name = "Я" if ch == "me" else "Они"
            words = self.interim[ch] or next((t for c, t in reversed(self.lines) if c == ch), "")
            metrics = self.ticker.fontMetrics()
            room = self.ticker.width() - 24 - metrics.horizontalAdvance(name + ": ") - 6
            words = metrics.elidedText(words, Qt.TextElideMode.ElideLeft, max(40, room))
            self.ticker.setText(f'<b style="color:{color}">{name}:</b> {_html.escape(words)}')
            if not self.ticker.isVisible():
                self.ticker.show()
                self.adjustSize()

        # -- protocol
        def handle(self, msg: dict) -> None:
            kind = msg.get("type")
            if kind == "quit":
                QApplication.instance().quit()
                return
            if kind == "level":
                self.level["me"] = max(self.level["me"], float(msg.get("me", 0.0)))
                self.level["them"] = max(self.level["them"], float(msg.get("them", 0.0)))
                self.dial.update()
                return
            if kind == "caption":
                ch = msg.get("ch")
                text = str(msg.get("text", "")).strip()
                if ch in self.interim and text:
                    if msg.get("final"):
                        self.lines.append((ch, text))
                        self.interim[ch] = ""
                    else:
                        self.interim[ch] = text
                    self.last_caption = _time.monotonic()
                    self.render_view()
                    self.show_ticker(ch)
                return
            if kind == "toast":
                self.title.setText(str(msg.get("text", "")))
                self.panel.show()
                self.adjustSize()
                return
            if kind == "expand":
                self.expanded = True
            elif kind == "confirm":
                self.confirm_kind = msg.get("kind", "start")
                self.confirm_yes = msg.get("yes", "Да")
                self.confirm_no = msg.get("no", "Нет")
                self.title.setText(msg.get("text", ""))
                if self.mode == "idle":
                    self.mode = "confirm"
            elif kind == "state":
                self.confirm_kind = ""
                self.mode = msg.get("state", self.mode)
                self.elapsed = float(msg.get("elapsed", self.elapsed))
                self.ok = msg.get("ok") or {}
                self.progress = msg.get("progress") or []
            elif kind == "error":
                self.confirm_kind = ""
                self.mode = "error"
                self.title.setText("⚠ " + str(msg.get("text", ""))[:160])
                self.done_timer.start(6000)
            elif kind == "done":
                self.confirm_kind = ""
                self.expanded = False
                self.mode = "done"
                self.title.setText("Расшифровка готова")
                self.done_timer.start(45000)
            self.refresh()
            self.show()

    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    bubble = Bubble()
    bridge = Bridge()
    bridge.message.connect(bubble.handle)

    def read_stdin() -> None:
        for line in sys.stdin:
            try:
                bridge.message.emit(json.loads(line))
            except ValueError:
                continue
        bridge.message.emit({"type": "quit"})

    threading.Thread(target=read_stdin, daemon=True).start()
    snapshot = os.environ.get("GDICTATE_BUBBLE_SNAPSHOT")
    if snapshot:  # debugging aid: render the current bubble to a PNG
        QTimer.singleShot(int(os.environ.get("GDICTATE_BUBBLE_SNAPSHOT_MS", "1200")), lambda: bubble.grab().save(snapshot))
    return app.exec()


if __name__ == "__main__":
    if "--child" in sys.argv:
        sys.exit(_run_child())
