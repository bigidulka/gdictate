from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .constants import PROJECT_DIR


@dataclass
class UserInstallAsset:
    id: str
    label: str
    path: str
    kind: str
    exists: bool
    executable: bool
    content: str


@dataclass
class UserInstallPlan:
    os: str
    installable: bool
    assets: list[UserInstallAsset]
    warnings: list[str]
    actions: list[str]


@dataclass
class UserInstallResult:
    ok: bool
    installed: list[str]
    warnings: list[str]
    actions: list[str]


def user_install_plan(home: Optional[Path] = None) -> UserInstallPlan:
    home = home or Path.home()
    if os.name == "nt":
        return _windows_plan(home)
    return _linux_plan(home)


def install_user_assets(home: Optional[Path] = None) -> UserInstallResult:
    target_home = home or Path.home()
    plan = user_install_plan(target_home)
    installed: list[str] = []
    warnings = list(plan.warnings)
    if not plan.installable:
        return UserInstallResult(False, installed, warnings, plan.actions)

    for asset in plan.assets:
        path = Path(asset.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(asset.content, encoding="utf-8")
        if asset.executable:
            path.chmod(path.stat().st_mode | 0o755)
        installed.append(str(path))

    if os.name != "nt" and shutil.which("systemctl") and target_home.resolve() == Path.home().resolve():
        legacy = target_home / ".config" / "systemd" / "user" / "gdictate-hotkeys.service"
        subprocess.run(
            ["systemctl", "--user", "disable", "--now", "gdictate-hotkeys.service"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if legacy.exists():
            try:
                legacy.unlink()
                installed.append(str(legacy))
            except OSError as exc:
                warnings.append(f"failed to remove legacy hotkey unit: {exc}")
        reload_result = subprocess.run(
            ["systemctl", "--user", "daemon-reload"],
            capture_output=True,
            text=True,
        )
        if reload_result.returncode != 0:
            warnings.append(reload_result.stderr.strip() or "systemd daemon-reload failed")
        else:
            enable_result = subprocess.run(
                ["systemctl", "--user", "enable", "gdictate-daemon.service"],
                capture_output=True,
                text=True,
            )
            if enable_result.returncode != 0:
                warnings.append(enable_result.stderr.strip() or "failed to enable gdictate-daemon.service")
            else:
                restart_result = subprocess.run(
                    ["systemctl", "--user", "restart", "gdictate-daemon.service"],
                    capture_output=True,
                    text=True,
                )
                if restart_result.returncode != 0:
                    warnings.append(restart_result.stderr.strip() or "failed to restart gdictate-daemon.service")

    return UserInstallResult(True, installed, warnings, plan.actions)


def _linux_plan(home: Path) -> UserInstallPlan:
    python = _python_command()
    gui_exec = _gui_command()
    service_path = home / ".config" / "systemd" / "user" / "gdictate-daemon.service"
    desktop_path = home / ".local" / "share" / "applications" / "gdictate.desktop"
    icon_path = PROJECT_DIR / "src-tauri" / "icons" / "icon.png"

    desktop_content = _desktop_entry(gui_exec, icon_path)
    writable = "".join(f"ReadWritePaths=-{_systemd_quote(path)}\n" for path in _extra_writable_paths(home))
    transcriber_env = home / ".config" / "gdictate" / "transcriber.env"
    daemon_environment = (
        "EnvironmentFile=-%h/.config/gdictate/transcriber.env\n" if transcriber_env.exists() else ""
    )
    assets = [
        UserInstallAsset(
            id="systemd_user_service",
            label="gdictate daemon user service",
            path=str(service_path),
            kind="systemd-user-service",
            exists=service_path.exists(),
            executable=False,
            content=(
                "[Unit]\n"
                "Description=gdictate speech daemon\n"
                "After=graphical-session.target pipewire.service pipewire-pulse.service\n"
                "Before=gdictate-hotkeys.service\n"
                "Conflicts=gdictate-hotkeys.service\n\n"
                "[Service]\n"
                f"{daemon_environment}"
                f"WorkingDirectory={PROJECT_DIR}\n"
                f"ExecStart={python} {PROJECT_DIR / 'gdictate.py'} --daemon\n"
                "Restart=on-failure\n"
                "RestartSec=2\n"
                "Nice=5\n"
                "IOSchedulingClass=idle\n"
                "NoNewPrivileges=true\n"
                "PrivateTmp=true\n"
                "ProtectSystem=strict\n"
                "ProtectHome=read-only\n"
                "ReadWritePaths=%h/.config/gdictate %h/.cache/gdictate\n"
                f"{writable}"
                "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK\n"
                "LockPersonality=true\n"
                "UMask=0077\n\n"
                "[Install]\n"
                "WantedBy=default.target\n"
            ),
        ),
        UserInstallAsset(
            id="desktop_entry",
            label="gdictate desktop launcher",
            path=str(desktop_path),
            kind="desktop-entry",
            exists=desktop_path.exists(),
            executable=False,
            content=desktop_content,
        ),
    ]
    actions = [
        "systemctl --user daemon-reload",
        "systemctl --user enable gdictate-daemon.service",
        "systemctl --user restart gdictate-daemon.service",
        "update-desktop-database ~/.local/share/applications  # optional",
    ]
    warnings: list[str] = []
    if not shutil.which("systemctl"):
        warnings.append("systemctl not found; daemon service file can be written but not enabled automatically.")
    if "tauri dev" in gui_exec:
        warnings.append("Release GUI binary not found; desktop entry falls back to npm run tauri:dev.")
    return UserInstallPlan(f"{sys.platform}", True, assets, warnings, actions)


def _windows_plan(home: Path) -> UserInstallPlan:
    startup = home / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    cmd_path = startup / "gdictate-daemon.cmd"
    python = _python_command()
    assets = [
        UserInstallAsset(
            id="startup_daemon_cmd",
            label="gdictate daemon startup command",
            path=str(cmd_path),
            kind="windows-startup-cmd",
            exists=cmd_path.exists(),
            executable=False,
            content=f'@echo off\r\ncd /d "{PROJECT_DIR}"\r\n"{python}" "{PROJECT_DIR / "gdictate.py"}" --daemon --no-ui\r\n',
        )
    ]
    return UserInstallPlan(
        f"Windows {sys.getwindowsversion().major}" if hasattr(sys, "getwindowsversion") else "Windows",
        True,
        assets,
        ["GUI startup shortcut is installer-owned; this source-tree asset starts the Python daemon only."],
        ["Place a gdictate app shortcut in Startup after installing the native package."],
    )


def _extra_writable_paths(home: Path) -> list[Path]:
    """Folders the sandboxed daemon must write besides config/cache:
    the meetings folder and a custom Chrome profile (live captions)."""
    from .meeting import default_meetings_dir
    from .settings import load_settings

    try:
        settings = load_settings()
    except (OSError, ValueError):
        return []
    allowed = (home / ".config" / "gdictate", home / ".cache" / "gdictate")
    candidates = [
        Path(settings.meeting.output_dir).expanduser() if settings.meeting.output_dir else default_meetings_dir(),
    ]
    if settings.chrome.profile_dir:
        candidates.append(Path(settings.chrome.profile_dir).expanduser())
    paths = []
    for path in candidates:
        path = path.resolve()
        if any(path == root or root in path.parents for root in allowed) or path in paths:
            continue
        try:
            path.mkdir(parents=True, exist_ok=True)  # systemd only binds existing paths
        except OSError:
            pass
        paths.append(path)
    return paths


def _systemd_quote(path: Path) -> str:
    text = str(path)
    return f'"{text}"' if any(ch.isspace() for ch in text) else text


def _python_command() -> str:
    if os.name == "nt":
        venv_python = PROJECT_DIR / ".venv" / "Scripts" / "python.exe"
        return str(venv_python if venv_python.exists() else "python")
    venv_python = PROJECT_DIR / ".venv" / "bin" / "python"
    return str(venv_python if venv_python.exists() else sys.executable)


def _gui_command() -> str:
    override = os.environ.get("GDICTATE_GUI_EXEC")
    if override:
        return override
    if os.name == "nt":
        release = PROJECT_DIR / "src-tauri" / "target" / "release" / "gdictate-app.exe"
        if release.exists():
            return str(release)
        installed = shutil.which("gdictate-app")
        if installed and _is_packaged_project():
            return installed
        return "npm run tauri:dev"
    release = PROJECT_DIR / "src-tauri" / "target" / "release" / "gdictate-app"
    if release.exists():
        return str(release)
    installed = shutil.which("gdictate-app")
    if installed:
        return installed
    return f"sh -lc 'cd {PROJECT_DIR} && npm run tauri:dev'"


def _is_packaged_project() -> bool:
    try:
        project = PROJECT_DIR.resolve()
    except OSError:
        project = PROJECT_DIR
    return str(project).startswith(("/usr/lib/gdictate", "/opt/gdictate"))


def _desktop_entry(command: str, icon_path: Path) -> str:
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=gdictate\n"
        "Comment=Streaming dictation and live transcription\n"
        f"Exec={command}\n"
        f"Icon={icon_path}\n"
        "Terminal=false\n"
        "Categories=Utility;AudioVideo;Accessibility;\n"
        "StartupNotify=false\n"
    )
