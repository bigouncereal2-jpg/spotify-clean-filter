"""Read what Spotify is playing (Windows media session) and mute only Spotify's audio."""
import asyncio
import threading
import time
from dataclasses import dataclass

import comtypes
import psutil
from pycaw.api.audiopolicy import IAudioSessionControl2, IAudioSessionManager2
from pycaw.constants import DEVICE_STATE, EDataFlow
from pycaw.utils import AudioSession, AudioUtilities
from winrt.windows.media.control import (
    GlobalSystemMediaTransportControlsSessionManager as SessionManager,
    GlobalSystemMediaTransportControlsSessionPlaybackStatus as PlaybackStatus,
)

SPOTIFY_EXE = "spotify.exe"


@dataclass(frozen=True)
class NowPlaying:
    title: str
    artist: str
    album: str
    duration: float | None
    position: float
    updated_at: float  # epoch seconds when `position` was true
    playing: bool
    can_skip: bool

    @property
    def key(self):
        return self.title, self.artist, self.album, round(self.duration or 0)

    def position_now(self, now: float | None = None) -> float:
        if not self.playing:
            return self.position
        return self.position + max(0.0, (now or time.time()) - self.updated_at)


class MediaWatcher(threading.Thread):
    """Polls the Windows media session for the Spotify desktop app."""

    def __init__(self, poll: float = 0.1):
        super().__init__(daemon=True, name="MediaWatcher")
        self.poll = poll
        self.now_playing: NowPlaying | None = None
        self.error = ""
        self._skip = threading.Event()
        self._stop = threading.Event()

    def request_skip(self):
        self._skip.set()

    def stop(self):
        self._stop.set()

    def run(self):
        asyncio.run(self._loop())

    async def _loop(self):
        manager = None
        props, props_at = None, 0.0
        while not self._stop.is_set():
            try:
                if manager is None:
                    manager = await SessionManager.request_async()
                session = next((s for s in manager.get_sessions()
                                if "spotify" in (s.source_app_user_model_id or "").lower()), None)
                if session is None:
                    self.now_playing, props = None, None
                else:
                    if props is None or time.monotonic() - props_at > 0.5:
                        props, props_at = await session.try_get_media_properties_async(), time.monotonic()
                    tl, info = session.get_timeline_properties(), session.get_playback_info()
                    end = tl.end_time.total_seconds()
                    self.now_playing = NowPlaying(
                        title=props.title or "", artist=props.artist or "", album=props.album_title or "",
                        duration=end if end > 0 else None,
                        position=tl.position.total_seconds(),
                        updated_at=tl.last_updated_time.timestamp(),
                        playing=info.playback_status == PlaybackStatus.PLAYING,
                        can_skip=bool(info.controls.is_next_enabled),
                    )
                    if self._skip.is_set():
                        self._skip.clear()
                        await session.try_skip_next_async()
                self.error = ""
            except Exception as e:  # media session can vanish mid-call when Spotify closes
                self.error, manager, props = str(e), None, None
                self.now_playing = None
            await asyncio.sleep(self.poll)


class SpotifyMuter:
    """Mutes Spotify's audio sessions on every output device. Use from a single thread."""

    def __init__(self):
        comtypes.CoInitialize()
        self.muted: bool | None = None  # None forces the first call to apply
        self._volumes, self._refreshed, self._names = [], 0.0, {}

    def _process_name(self, pid: int) -> str:
        if pid not in self._names:
            try:
                self._names[pid] = psutil.Process(pid).name().lower()
            except psutil.Error:
                self._names[pid] = ""
        return self._names[pid]

    def refresh(self):
        volumes = []
        devices = AudioUtilities.GetDeviceEnumerator().EnumAudioEndpoints(
            EDataFlow.eRender.value, DEVICE_STATE.ACTIVE.value)
        for i in range(devices.GetCount()):
            try:
                mgr = devices.Item(i).Activate(IAudioSessionManager2._iid_, comtypes.CLSCTX_ALL, None)
                sessions = mgr.QueryInterface(IAudioSessionManager2).GetSessionEnumerator()
                for j in range(sessions.GetCount()):
                    session = AudioSession(sessions.GetSession(j).QueryInterface(IAudioSessionControl2))
                    if session.ProcessId and self._process_name(session.ProcessId) == SPOTIFY_EXE:
                        volumes.append(session.SimpleAudioVolume)
            except comtypes.COMError:
                continue
        self._volumes, self._refreshed = volumes, time.monotonic()

    @property
    def found(self) -> bool:
        return bool(self._volumes)

    def set_muted(self, muted: bool):
        """Instant: only touches the cached sessions. Call maintain() regularly to pick up new ones."""
        if muted == self.muted:
            return
        if not self._volumes:
            self.refresh()
        self._apply(muted)
        self.muted = muted

    def _apply(self, muted: bool):
        for vol in self._volumes:
            try:
                vol.SetMute(int(muted), None)
            except comtypes.COMError:
                self._refreshed = 0.0

    def maintain(self, every: float = 2.0):
        """Re-scan audio sessions (Spotify can open new ones) and keep them muted if we're muting."""
        if time.monotonic() - self._refreshed > every:
            self.refresh()
            if self.muted:
                self._apply(True)
