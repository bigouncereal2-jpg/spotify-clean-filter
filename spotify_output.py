"""Choose which output device the Spotify desktop app plays to (its own 'audio.device_selected' pref).

Spotify only reads this pref at startup, so changing it means restarting Spotify.
"""
import asyncio
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import psutil
from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as SessionManager

SPOTIFY_DIR = Path(os.environ.get("APPDATA", "")) / "Spotify"
_KEY = "audio.device_selected"


def user_prefs() -> Path | None:
    users = sorted((SPOTIFY_DIR / "Users").glob("*-user/prefs"), key=lambda p: p.stat().st_mtime, reverse=True)
    return users[0] if users else None


def _decode(raw: str) -> dict | None:
    try:
        return json.loads(raw.replace('\\"', '"').replace("\\\\", "\\"))
    except json.JSONDecodeError:
        return None


def selected_device(prefs: Path | None = None) -> dict | None:
    prefs = prefs or user_prefs()
    if not prefs or not prefs.exists():
        return None
    m = re.search(rf'^{re.escape(_KEY)}="(.*)"\s*$', prefs.read_text(encoding="utf-8"), re.M)
    return _decode(m.group(1)) if m else None


def device_before_filter() -> dict | None:
    """The device Spotify used before Clean Filter first changed it (kept in the prefs backup)."""
    prefs = user_prefs()
    return selected_device(prefs.with_name("prefs.cleanfilter-backup")) if prefs else None


def device_entry(device_id: str, friendly_name: str) -> dict:
    m = re.match(r"^(.*?) \((.*)\)$", friendly_name)
    desc, iface = (m.group(1), m.group(2)) if m else (friendly_name, friendly_name)
    return {"desc": desc, "excl": False, "id": device_id, "iface": iface, "name": friendly_name}


def _write_pref(entry: dict | None):
    prefs = user_prefs()
    if not prefs:
        raise FileNotFoundError("Couldn't find Spotify's settings file. Open Spotify once and log in")
    backup = prefs.with_name("prefs.cleanfilter-backup")
    if not backup.exists():
        shutil.copy2(prefs, backup)
    lines = [ln for ln in prefs.read_text(encoding="utf-8").splitlines() if not ln.startswith(_KEY + "=")]
    if entry:
        value = json.dumps(entry, separators=(",", ":")).replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'{_KEY}="{value}"')
    prefs.write_text("\n".join(lines) + "\n", encoding="utf-8")


def spotify_processes():
    return [p for p in psutil.process_iter(["name", "exe"]) if (p.info["name"] or "").lower() == "spotify.exe"]


def spotify_exe() -> Path:
    for p in spotify_processes():
        if p.info.get("exe"):
            return Path(p.info["exe"])
    return SPOTIFY_DIR / "Spotify.exe"


async def _media_session(timeout: float):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        mgr = await SessionManager.request_async()
        s = next((x for x in mgr.get_sessions() if "spotify" in (x.source_app_user_model_id or "").lower()), None)
        if s:
            return s
        await asyncio.sleep(0.5)
    return None


async def _restart(entry: dict | None, resume: bool):
    exe = spotify_exe()
    session = await _media_session(1)
    was_playing = resume
    if session:
        was_playing = was_playing or session.get_playback_info().playback_status == 4
        await session.try_pause_async()
    procs = spotify_processes()
    for p in procs:
        try:
            p.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(procs, timeout=10)
    _write_pref(entry)
    subprocess.Popen([str(exe), "--minimized"], close_fds=True, creationflags=subprocess.DETACHED_PROCESS)
    session = await _media_session(30)
    if session and was_playing:
        for _ in range(10):
            await asyncio.sleep(1.5)
            await session.try_play_async()
            if session.get_playback_info().playback_status == 4:
                break


def set_spotify_output(entry: dict | None, resume: bool = False):
    """Point Spotify at a device (entry from device_entry) or back to the system default (None), then restart it."""
    asyncio.run(_restart(entry, resume))
