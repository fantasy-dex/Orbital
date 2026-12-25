"""Dummy game executables for PLAY_ON_DESKTOP quests.

Discord's desktop client detects games by matching the path of a running
process against Discord's public detectable list, and it needs the process
to own a window. Orbital copies a tiny windowed stub to the executable path
named by the game's detectable entry (for example games/<app id>/win64/cs2.exe),
titles the window with the game name and keeps it alive. Discord's own client
then believes the game is running and sends the quest heartbeats itself.
No client patching, no injected state.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"
CREATE_NO_WINDOW = 0x08000000
# subprocess raises ValueError for creationflags on non-Windows platforms,
# which would crash the whole run on the Linux CI runner.
_SUBPROCESS_FLAGS = CREATE_NO_WINDOW if IS_WINDOWS else 0

WINDOW_STUB = Path(__file__).with_name("windowstub.exe")

STUB_SOURCES = [
    r"C:\Windows\System32\ping.exe",
    r"C:\Windows\System32\timeout.exe",
]


def sanitize(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9 _.-]", "", name).strip() or "game"


def find_stub_source() -> tuple[str, str]:
    """Return (path, kind) of the system binary to use as the stub body."""
    for source in STUB_SOURCES:
        if Path(source).is_file():
            kind = "ping" if "ping" in source.lower() else "timeout"
            return source, kind
    raise RuntimeError("no system stub binary found (expected ping.exe in System32)")


def _safe_relative(name: str) -> Path:
    """Turn a detectable-list executable path into a safe relative path."""
    parts = [sanitize(part) for part in re.split(r"[\\/]+", str(name)) if part]
    parts = [part for part in parts if part not in (".", "..")]
    return Path(*parts) if parts else Path("game.exe")


def game_executable(app: dict, detectable: dict | None = None) -> tuple[str, str]:
    """Return (relative exe path, game name) for a quest application.

    Discord matches the end of the process path against its detectable list,
    so the stub must sit at the exact relative path the list names (for
    example ``win64/cs2.exe``). The app metadata endpoint no longer carries
    executables, so the detectable entry is the first source, then the app
    metadata, then the game name.
    """
    name = sanitize(str(app.get("name") or "game"))
    entries = []
    if isinstance(detectable, dict):
        entries.extend(detectable.get("executables") or [])
    entries.extend(app.get("executables") or [])
    names = []
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        if entry.get("os") not in (None, "win32"):
            continue
        if entry.get("is_launcher"):
            continue
        names.append(str(entry["name"]).lstrip(">"))
    if not names:
        names = [f"{name}.exe"]
    # A plain file name matches in any folder; nested ones must keep their folders.
    names.sort(key=lambda value: (value.count("/") + value.count("\\"), len(value)))
    return str(_safe_relative(names[0])), name


def prepare_stub(games_dir: Path, app_id: str, exe_name: str) -> tuple[Path, str]:
    """Create the dummy executable at the game's detectable relative path.

    Returns (path_to_dummy, stub_kind). The window stub is a tiny WinForms
    executable; Discord only detects a process that owns a window.
    """
    target_dir = games_dir / app_id
    target_dir.mkdir(parents=True, exist_ok=True)
    kind_marker = target_dir / "stub.kind"
    exe_path = target_dir / _safe_relative(exe_name)
    exe_path.parent.mkdir(parents=True, exist_ok=True)
    if IS_WINDOWS and WINDOW_STUB.is_file():
        data = WINDOW_STUB.read_bytes()
        if not exe_path.is_file() or exe_path.read_bytes() != data:
            exe_path.write_bytes(data)
        kind_marker.write_text("window", encoding="utf-8")
        return exe_path, "window"
    if not exe_path.is_file():
        source, kind = find_stub_source()
        shutil.copyfile(source, exe_path)
        kind_marker.write_text(kind, encoding="utf-8")
        return exe_path, kind
    kind = kind_marker.read_text(encoding="utf-8").strip() if kind_marker.is_file() else "ping"
    return exe_path, kind


def launch_stub(exe_path: Path, kind: str, duration_seconds: int, title: str = "") -> subprocess.Popen:
    """Run the stub. The window stub closes itself after duration_seconds;
    ping.exe sends one echo per second, so N pings stay alive for ~N seconds."""
    if kind == "window":
        args = [str(exe_path), title or "Game", str(max(30, duration_seconds))]
    elif kind == "ping":
        args = [str(exe_path), "-n", str(max(2, duration_seconds + 5)), "127.0.0.1"]
    else:
        args = [str(exe_path), "/t"]
    return subprocess.Popen(
        args,
        creationflags=_SUBPROCESS_FLAGS,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
    )


def discord_running() -> bool:
    if not IS_WINDOWS:
        return False
    try:
        output = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq Discord.exe"],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=_SUBPROCESS_FLAGS,
        ).stdout
        return "Discord.exe" in output
    except (OSError, subprocess.SubprocessError):
        return True


def stop(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=10)
    except (OSError, subprocess.SubprocessError):
        try:
            proc.kill()
        except OSError:
            pass


def running_process_names() -> set[str]:
    if not IS_WINDOWS:
        return set()
    try:
        output = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=_SUBPROCESS_FLAGS,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    names = set()
    for line in output.splitlines():
        parts = [p.strip('"') for p in line.split('","')]
        if parts and parts[0]:
            names.add(parts[0].lower())
    return names


def cleanup_leftovers(games_dir: Path) -> None:
    """Best-effort removal of stub folders whose processes are gone."""
    if not games_dir.is_dir():
        return
    running = running_process_names()
    for child in games_dir.iterdir():
        if not child.is_dir():
            continue
        if any(exe.name.lower() in running for exe in child.rglob("*.exe")):
            continue
        shutil.rmtree(child, ignore_errors=True)
