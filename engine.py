"""The profanity delay.

Spotify plays into a silent virtual cable. We capture its audio, split off the vocals, run speech
recognition, and play a cleaned copy to the real speakers `delay` seconds later:

  * a heard swear (or a swear in the synced lyrics) -> silence
  * singing we couldn't make out with confidence (strict mode) -> vocals removed, beat keeps playing
  * everything else -> plays normally

Audio that hasn't been fully checked yet is never played (it comes out as silence).
"""
import collections
import re
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path

import comtypes
import numpy as np
import psutil
import sounddevice as sd

import lyrics as lyrics_mod
import spotify_output
import swears as swears_mod
from capture import ProcessLoopback
from spotify import MediaWatcher, SpotifyMuter

RATE = 44100
FRAME = 441  # decisions are made per 10 ms
FPS = RATE // FRAME
CLEAN, NO_VOCALS, SILENCE, UNCHECKED = 0, 1, 2, 3  # SILENCE = "a swear": silent or beat-only (setting)
RING_SECONDS = 120
WIN, HOP, EDGE = 9.0, 3.0, 1.0  # speech recognition window, hop and ignored edge (seconds)
SEP_STEP, SEP_MARGIN = 2 * RATE, RATE // 2
CONFIDENT = 0.55
VOICED_FLOOR = 0.0015  # vocals count as singing above max(floor, VOICED_RATIO * loud level of the song)
VOICED_RATIO = 0.03


@dataclass
class Settings:
    strict: bool = True
    include_mild: bool = True
    delay: float = 14.0
    margin: float = 0.5
    output_device: str = ""
    model: str = "large-v3"
    second_model: str = "large-v3-turbo"  # strict mode only
    swear_cut: str = "vocals"  # "vocals": the beat keeps playing, filtered so no word can be made out; "silence"


class Ring:
    def __init__(self, channels: int, seconds: float = RING_SECONDS, dtype=np.float32):
        self.size = int(seconds * RATE)
        self.data = np.zeros((self.size, channels), dtype)
        self.head = 0  # absolute index of the next sample to write

    def _slices(self, start: int, n: int):
        i = start % self.size
        first = min(n, self.size - i)
        return (slice(i, i + first), slice(0, n - first)), first

    def write_at(self, start: int, x: np.ndarray):
        if len(x) > self.size:
            start, x = start + len(x) - self.size, x[-self.size:]
        (a, b), first = self._slices(start, len(x))
        self.data[a], self.data[b] = x[:first], x[first:]

    def append(self, x: np.ndarray):
        self.write_at(self.head, x)
        self.head += len(x)

    def read(self, start: int, n: int) -> np.ndarray:
        if start < self.head - self.size or n <= 0:
            return np.zeros((max(n, 0), self.data.shape[1]), self.data.dtype)
        (a, b), _ = self._slices(start, n)
        return np.concatenate([self.data[a], self.data[b]])


@dataclass
class Mark:
    sample: int
    key: tuple
    title: str
    artist: str
    position: float
    playing: bool


@dataclass
class Event:
    at: float
    kind: str
    text: str
    track: str


@dataclass
class Shared:
    """State the UI reads."""
    status: str = "starting"
    detail: str = ""
    warnings: list = field(default_factory=list)
    events: collections.deque = field(default_factory=lambda: collections.deque(maxlen=40))
    words: collections.deque = field(default_factory=lambda: collections.deque(maxlen=400))
    silenced: int = 0
    vocals_removed_s: float = 0.0
    model_device: str = ""
    separation: str = ""


def spotify_root_pid() -> int | None:
    procs = [p for p in psutil.process_iter(["name", "ppid"]) if (p.info["name"] or "").lower() == "spotify.exe"]
    pids = {p.pid for p in procs}
    roots = [p.pid for p in procs if p.info["ppid"] not in pids]
    return roots[0] if roots else None


def find_output_device(name: str, avoid: str):
    """WASAPI output device index by name (None if it isn't connected); no name = Windows' default output."""
    apis = sd.query_hostapis()
    wasapi = next((i for i, a in enumerate(apis) if a["name"] == "Windows WASAPI"), None)
    devices = [(i, d) for i, d in enumerate(sd.query_devices())
               if d["hostapi"] == wasapi and d["max_output_channels"] >= 2]
    match = next((i for i, d in devices if name and d["name"] == name), None)
    if match is None and not name and wasapi is not None:
        default = apis[wasapi]["default_output_device"]
        match = default if default >= 0 else None
    if match is not None and avoid and sd.query_devices(match)["name"].startswith(avoid):
        match = next((i for i, d in devices if not d["name"].startswith(avoid)), None)
    return match


class FilterEngine:
    def __init__(self, base: Path, settings: Settings, sink_name: str = "CABLE Input"):
        self.base, self.settings, self.sink_name = Path(base), settings, sink_name
        self.shared = Shared()
        self.mix, self.vox, self.safe = Ring(2), Ring(2), Ring(2)  # safe = beat-only with speech band cut
        self.dec = np.zeros(RING_SECONDS * FPS, np.int8)
        self.level = np.zeros(RING_SECONDS * FPS, np.float32)  # vocal loudness per frame
        self.mix_level = np.zeros(RING_SECONDS * FPS, np.float32)  # song loudness per frame
        self.final_sample = 0
        self.final_floor: int | None = None  # nothing before this was ever analyzed
        self.sep_start = self.sep_done = 0
        self.marks: collections.deque = collections.deque(maxlen=20000)
        self.play_cursor: int | None = None
        self.swears = swears_mod.SwearList.load(self.base / "words.txt")
        self._words_mtime = (self.base / "words.txt").stat().st_mtime
        self.lyrics_client = lyrics_mod.LyricsClient(self.base / "cache")
        self.lyrics: dict = {}  # track key -> mute windows [(start, end, severity)]
        self.watcher = MediaWatcher()
        self.isolator = None
        self.recognizer = None
        self.recognizer2 = None
        self.routed = False
        self.level_ref = 0.0
        self.running = True
        self.offline = False  # tests feed a file faster than real time: never skip ahead
        self._stream = None
        self._output_lock = threading.Lock()
        self._threads = []

    # ---------- lifecycle ----------
    def start(self):
        self.watcher.start()
        for target in (self._load_models, self._capture_loop, self._separate_loop, self._asr_loop, self._watch_loop):
            t = threading.Thread(target=self._guard(target), daemon=True, name=target.__name__)
            t.start()
            self._threads.append(t)
        self.open_output()

    def stop(self):
        self.running = False
        self.watcher.stop()
        if self._stream:
            self._stream.close()
        try:  # don't leave Spotify muted in the Windows mixer after we quit
            muter = SpotifyMuter()
            muter.refresh()
            muter._apply(False)
        except comtypes.COMError:
            pass

    def _guard(self, fn):
        def run():
            try:
                fn()
            except Exception as e:  # a dead worker means unchecked audio: fail closed and say why
                self.shared.status, self.shared.detail = "error", f"{fn.__name__}: {e}"
                traceback.print_exc()
                self.final_sample = -1
        return run

    def open_output(self):
        """(Re)open the speakers. If they can't be opened, say so and let the watchdog retry."""
        with self._output_lock:
            if self._stream:
                self._stream.close()
            self._stream = None
            sd._terminate()  # rescan devices so a reconnected speaker is found again
            sd._initialize()
            name = self.settings.output_device
            index = find_output_device(name, self.sink_name)
            try:
                if index is None:
                    raise sd.PortAudioError("not connected")
                stream = sd.OutputStream(device=index, samplerate=RATE, channels=2, dtype="float32",
                                         callback=self._play, latency=0.25, blocksize=2048,
                                         extra_settings=sd.WasapiSettings(auto_convert=True))
                stream.start()
            except sd.PortAudioError:
                self.output_missing, self.output_name = name or "Your speakers", ""
                return
            self._stream, self.output_missing = stream, ""
            self._last_play = time.monotonic()
            self.output_name = sd.query_devices(index)["name"]

    def _load_models(self):
        from vocals import VocalIsolator
        self.shared.status = "loading"
        self.shared.detail = "Loading the vocal splitter"
        self.isolator = VocalIsolator(self.base / "models" / "Kim_Vocal_2.onnx")
        self.shared.separation = self.isolator.provider.replace("ExecutionProvider", "")
        self.shared.detail = "Loading speech recognition"
        from asr import Recognizer
        self.recognizer = Recognizer(self.settings.model, self.base / "models")
        self.recognizer2 = Recognizer(self.settings.second_model, self.base / "models")
        self.shared.model_device = self.recognizer.device
        self.shared.status, self.shared.detail = "filtering", ""

    # ---------- 1. capture ----------
    def _capture_loop(self):
        comtypes.CoInitialize()
        cap, pid, last_pid_check = None, None, 0.0
        clock0 = time.monotonic()
        while self.running:
            now = time.monotonic()
            if now - last_pid_check > 2.0:
                last_pid_check = now
                new_pid = spotify_root_pid()
                if new_pid != pid:
                    pid, cap = new_pid, None
                if pid and cap is None:
                    try:
                        cap = ProcessLoopback(pid, RATE, 2)
                        cap.start()
                    except (OSError, comtypes.COMError, RuntimeError):
                        cap = None
            try:
                data = cap.read() if cap else np.zeros((0, 2), np.float32)
            except (OSError, comtypes.COMError):
                cap, data, last_pid_check = None, np.zeros((0, 2), np.float32), 0.0
            expected = int((now - clock0) * RATE)
            if len(data):
                self._append(data)
            elif expected - self.mix.head > 0.2 * RATE:
                self._append(np.zeros((expected - self.mix.head - int(0.05 * RATE), 2), np.float32))
            if self.mix.head > expected:
                clock0 = now - self.mix.head / RATE
            time.sleep(0.01)

    def _append(self, data: np.ndarray):
        start = self.mix.head
        np_ = self.watcher.now_playing
        if np_ and (not self.marks or self.marks[-1].key != np_.key or start - self.marks[-1].sample > RATE):
            self.marks.append(Mark(start, np_.key, np_.title, np_.artist, np_.position_now(), np_.playing))
            if np_.key not in self.lyrics:
                self.lyrics[np_.key] = None
                threading.Thread(target=self._fetch_lyrics, args=(np_,), daemon=True).start()
        f0, f1 = start // FRAME, (start + len(data)) // FRAME + 1
        idx = np.arange(f0, f1) % len(self.dec)
        self.dec[idx] = CLEAN
        self.mix.append(data)
        whole = np.arange(f0, self.mix.head // FRAME)
        if len(whole):
            frames = self.mix.read(whole[0] * FRAME, len(whole) * FRAME).reshape(len(whole), FRAME, 2)
            self.mix_level[whole % len(self.mix_level)] = np.sqrt((frames ** 2).mean(axis=(1, 2)))

    def _fetch_lyrics(self, np_):
        song = self.lyrics_client.fetch(np_.title, np_.artist, np_.duration)
        windows = []
        if song.status == "timed":
            s = self.settings
            windows += [(a, b, NO_VOCALS) for a, b in lyrics_mod.mute_windows(song, self.swears, s.include_mild, True, s.margin)]
            windows += [(a, b, SILENCE) for a, b in lyrics_mod.mute_windows(song, self.swears, s.include_mild, False, s.margin)]
        self.lyrics[np_.key] = {"status": song.status, "windows": windows}

    # ---------- 2. vocal separation ----------
    def _separate_loop(self):
        from vocals import CHUNK, speech_band_cut
        while self.running and self.isolator is None:
            time.sleep(0.2)
        self.sep_start = self.sep_done = max(0, self.mix.head - 2 * RATE) // FRAME * FRAME
        while self.running:
            end = self.sep_done + SEP_STEP
            if self.mix.head < end + SEP_MARGIN:
                time.sleep(0.05)
                continue
            chunk_start = end + SEP_MARGIN - CHUNK
            mix = self.mix.read(chunk_start, CHUNK) if chunk_start >= 0 else np.pad(
                self.mix.read(0, CHUNK + chunk_start), ((-chunk_start, 0), (0, 0)))
            region = slice(CHUNK - SEP_MARGIN - SEP_STEP, CHUNK - SEP_MARGIN)
            if np.abs(mix).max() < 1e-4:
                vox = safe = np.zeros((SEP_STEP, 2), np.float32)
            else:
                full = self.isolator.separate_chunk(mix)
                vox, safe = full[region], speech_band_cut(mix - full)[region]
            self.vox.write_at(self.sep_done, vox)
            self.safe.write_at(self.sep_done, safe)
            n = len(vox) // FRAME
            lv = np.sqrt((vox[:n * FRAME].reshape(n, FRAME, 2) ** 2).mean(axis=(1, 2)))
            self.level[np.arange(self.sep_done // FRAME, self.sep_done // FRAME + n) % len(self.level)] = lv
            self.sep_done = end
            if not self.offline and self.mix.head - self.sep_done > 6 * RATE:  # fell far behind (e.g. GPU busy): skip ahead
                skip_to = (self.mix.head - 2 * RATE) // FRAME * FRAME
                self._mark_unchecked(self.sep_done, skip_to)
                self.sep_done = skip_to

    # ---------- 3. speech recognition + decisions ----------
    def _asr_loop(self):
        from asr import to_16k_mono
        while self.running and (self.recognizer is None or self.sep_done == 0):
            time.sleep(0.2)
        win, hop, edge = int(WIN * RATE), int(HOP * RATE), int(EDGE * RATE)
        next_start = self.sep_start
        first = True
        while self.running:
            self._reload_words()
            if self.sep_done < next_start + win:
                time.sleep(0.05)
                continue
            if not self.offline and self.sep_done - (next_start + win) > 4 * RATE:  # behind: jump, leaving a gap that stays silent
                jump_to = (self.sep_done - win) // FRAME * FRAME
                self._mark_unchecked(self.final_sample, jump_to)
                next_start, first = jump_to, True
            vox = self.vox.read(next_start, win)
            sev = self._window_severity(next_start, vox, to_16k_mono(vox, RATE))
            lo = 0 if first else edge
            f0 = (next_start + lo) // FRAME
            f1 = (next_start + win - edge) // FRAME
            idx = np.arange(f0, f1) % len(self.dec)
            self.dec[idx] = np.maximum(self.dec[idx], sev[lo // FRAME:(win - edge) // FRAME])
            new_final = next_start + hop + edge
            self._apply_lyrics(max(self.final_sample, (next_start + lo) // FRAME * FRAME), new_final)
            self._log_decisions(max(self.final_sample, 0), new_final)
            if self.final_floor is None:
                self.final_floor = next_start
            self.final_sample = max(self.final_sample, new_final)
            first = False
            next_start += hop

    def _mark_unchecked(self, s0: int, s1: int):
        """Audio we had to skip can never be played: silence it for good."""
        if s1 > s0:
            idx = np.arange(s0 // FRAME, s1 // FRAME + 1) % len(self.dec)
            self.dec[idx] = UNCHECKED

    def _reload_words(self):
        path = self.base / "words.txt"
        try:
            mtime = path.stat().st_mtime
            if mtime != self._words_mtime:
                self.swears, self._words_mtime = swears_mod.SwearList.load(path), mtime
        except (OSError, UnicodeDecodeError):
            pass

    def _window_severity(self, start: int, vox: np.ndarray, v16: np.ndarray) -> np.ndarray:
        s = self.settings
        n_frames = len(vox) // FRAME
        sev = np.zeros(n_frames, np.int8)
        rms = np.sqrt((vox[:n_frames * FRAME].reshape(n_frames, FRAME, 2) ** 2).mean(axis=(1, 2)))
        mix = self.mix.read(start, n_frames * FRAME)
        loud = float(np.percentile(np.sqrt((mix.reshape(n_frames, FRAME, 2) ** 2).mean(axis=(1, 2))), 90))
        self.level_ref = max(loud, 0.9 * self.level_ref + 0.1 * loud)
        threshold = max(VOICED_FLOOR, VOICED_RATIO * self.level_ref)
        voiced = np.convolve(rms > threshold, np.ones(5), mode="same") > 0
        if not voiced.any():
            return sev
        from asr import EXPLICIT_PROMPT, to_16k_mono
        words = self.recognizer.words(v16)
        extra = []
        if s.strict and self.recognizer2:  # alternate between the vocals and the full mix (ad-libs hide in the mix)
            heard_by = v16 if (start // int(HOP * RATE)) % 2 == 0 else to_16k_mono(mix, RATE)
            extra = self.recognizer2.words(heard_by, EXPLICIT_PROMPT)
        covered = np.zeros(n_frames, bool)
        n_confident = 0

        def frames(a, b):
            return max(0, int(a * FPS)), min(n_frames, int(np.ceil(b * FPS)))

        for w in words:
            is_swear = self.swears.is_swear(w.text, s.include_mild)
            if is_swear:
                a, b = frames(w.start - s.margin, w.end + s.margin)
                sev[a:b] = SILENCE
            elif w.prob >= CONFIDENT:
                a, b = frames(w.start - 0.25, w.end + 0.25)
                covered[a:b] = True
                n_confident += 1
            self.shared_word(start + int(w.start * RATE), w, is_swear)
        for w in extra:  # only its swears count; its other words can be made up, so they never mark audio clean
            if self.swears.is_swear(w.text, s.include_mild):
                a, b = frames(w.start - s.margin, w.end + s.margin)
                sev[a:b] = SILENCE
                self.shared_word(start + int(w.start * RATE), w, True)
        if s.strict:
            voiced_s = voiced.sum() / FPS
            texts = [re.sub(r"\W", "", w.text.lower()) for w in words]
            looping = any(texts[i] == texts[i + 1] == texts[i + 2] for i in range(len(texts) - 2) if texts[i])
            if looping or (voiced_s > 1.5 and n_confident / voiced_s < 0.8):
                covered[:] = False
            unsure = voiced & ~covered
            unsure = np.convolve(unsure, np.ones(21), mode="same") > 0
            sev[unsure & (sev < NO_VOCALS)] = NO_VOCALS
        return sev

    def shared_word(self, sample: int, w, is_swear: bool):
        dq = self.shared.words
        if dq and sample <= dq[-1]["sample"] + int(0.05 * RATE):
            if is_swear:  # a later window heard a swear where an earlier one didn't: show the swear instead
                for item in reversed(dq):
                    if abs(item["sample"] - sample) < 0.4 * RATE:
                        item.update(text=w.text, swear=True, unsure=False)
                        break
                    if item["sample"] < sample - RATE:
                        break
            return
        dq.append({"sample": sample, "end": sample + int((w.end - w.start) * RATE), "text": w.text,
                   "swear": bool(is_swear), "unsure": bool(w.prob < CONFIDENT)})

    def _song_position(self, sample: int):
        for m in reversed(self.marks):
            if m.sample <= sample:
                return m, m.position + ((sample - m.sample) / RATE if m.playing else 0.0)
        return None, None

    def _apply_lyrics(self, s0: int, s1: int):
        for f in range(s0 // FRAME, s1 // FRAME):
            mark, pos = self._song_position(f * FRAME)
            info = self.lyrics.get(mark.key) if mark else None
            if not info:
                continue
            for a, b, sev in info["windows"]:
                if a <= pos <= b:
                    i = f % len(self.dec)
                    self.dec[i] = max(self.dec[i], sev)

    def _log_decisions(self, s0: int, s1: int):
        if s1 <= s0:
            return
        f0, f1 = s0 // FRAME, s1 // FRAME
        d = self.dec[np.arange(f0, f1) % len(self.dec)]
        self.shared.vocals_removed_s += float((d == NO_VOCALS).sum()) / FPS
        starts = np.flatnonzero((d == SILENCE) & (np.r_[CLEAN, d[:-1]] != SILENCE))
        for i in starts:
            sample = (f0 + i) * FRAME
            near = [w for w in list(self.shared.words) if abs(w["sample"] - sample) < 1.2 * RATE and w["swear"]]
            mark, _ = self._song_position(sample)
            self.shared.silenced += 1
            text = self.swears.censor(near[0]["text"], True) if near else "lyrics"
            self.shared.events.append(Event(time.time(), "silenced", text, mark.title if mark else ""))

    # ---------- 4. playback ----------
    def _play(self, outdata, frames, time_info, status):
        self._last_play = time.monotonic()
        delay = int(self.settings.delay * RATE)
        head = self.mix.head
        if self.play_cursor is None:
            if head < delay:
                outdata.fill(0)
                return
            self.play_cursor = head - delay
        lag = head - self.play_cursor
        if lag > delay + RATE:
            self.play_cursor = head - delay
        elif lag < delay - RATE:
            outdata.fill(0)
            return
        outdata[:] = self.render(self.play_cursor, frames, live=True)
        self.play_cursor += frames

    def render(self, start: int, frames: int, live: bool = False) -> np.ndarray:
        """Cleaned audio for [start, start + frames): plays, vocals removed, or silence. Unchecked = silence."""
        pad = 220
        positions = np.arange(start - pad, start + frames + pad)
        dec = self.dec[(positions // FRAME) % len(self.dec)]
        floor = self.final_floor
        unchecked = ((positions >= self.final_sample) | (floor is None) | (positions < (floor or 0))
                     | (self.final_sample < 0) | (live and not self.routed) | (dec == UNCHECKED))
        g_mix = np.where(unchecked, 0.0, dec == CLEAN).astype(np.float32)
        g_ins = np.where(unchecked, 0.0, dec == NO_VOCALS).astype(np.float32)
        beat_on_swears = self.settings.swear_cut == "vocals"
        g_safe = np.where(unchecked | (not beat_on_swears), 0.0, dec == SILENCE).astype(np.float32)

        def smooth(g):  # 10 ms moving average so cuts don't click
            c = np.concatenate([[0.0], np.cumsum(g, dtype=np.float64)])
            return ((c[2 * pad + 1:] - c[:-2 * pad - 1]) / (2 * pad + 1))[:frames, None].astype(np.float32)
        mix, vox = self.mix.read(start, frames), self.vox.read(start, frames)
        out = mix * smooth(g_mix) + (mix - vox) * smooth(g_ins)
        if beat_on_swears:
            out += self.safe.read(start, frames) * smooth(g_safe)
        return out

    # ---------- safety watchdog ----------
    def _watch_loop(self):
        muter = SpotifyMuter()
        while self.running:
            active = [d for d, state in self._spotify_sessions(muter) if state == 1]
            if active:  # Spotify is playing: it must be playing into the cable, or it gets muted
                self.routed = all(d.startswith(self.sink_name) for d in active)
                muter.set_muted(not self.routed)
            else:  # paused: go by Spotify's output setting
                pref = spotify_output.selected_device() or {}
                self.routed = pref.get("name", "").startswith(self.sink_name)
                if self.routed:
                    muter.set_muted(False)
            muter.maintain()
            stalled = self._stream is not None and time.monotonic() - self._last_play > 3
            if self._stream is None or not self._stream.active or stalled:  # speakers gone or back (Bluetooth)
                if time.monotonic() - getattr(self, "_last_open", 0) > 3:
                    self._last_open = time.monotonic()
                    self.open_output()
            self.shared.warnings = self._cable_listeners()
            if not self.routed and self.shared.status == "filtering":
                self.shared.status = "unrouted"
            elif self.routed and self.shared.status == "unrouted":
                self.shared.status = "filtering"
            time.sleep(1.0)

    def _spotify_sessions(self, muter: SpotifyMuter):
        from pycaw.api.audiopolicy import IAudioSessionControl2, IAudioSessionManager2
        from pycaw.utils import AudioSession, AudioUtilities
        out = []
        devices = AudioUtilities.GetDeviceEnumerator().EnumAudioEndpoints(0, 1)
        for i in range(devices.GetCount()):
            try:
                dev = devices.Item(i)
                name = AudioUtilities.CreateDevice(dev).FriendlyName
                mgr = dev.Activate(IAudioSessionManager2._iid_, comtypes.CLSCTX_ALL, None)
                se = mgr.QueryInterface(IAudioSessionManager2).GetSessionEnumerator()
                for j in range(se.GetCount()):
                    s = AudioSession(se.GetSession(j).QueryInterface(IAudioSessionControl2))
                    if s.ProcessId and muter._process_name(s.ProcessId) == "spotify.exe":
                        out.append((name, s.State))
            except comtypes.COMError:
                continue
        return out

    def _cable_listeners(self) -> list:
        """Anything recording the cable's other end would hear unfiltered Spotify."""
        from pycaw.api.audiopolicy import IAudioSessionControl2, IAudioSessionManager2
        from pycaw.utils import AudioSession, AudioUtilities
        warnings = []
        devices = AudioUtilities.GetDeviceEnumerator().EnumAudioEndpoints(1, 1)
        for i in range(devices.GetCount()):
            try:
                dev = devices.Item(i)
                name = AudioUtilities.CreateDevice(dev).FriendlyName
                if not name.startswith(self.sink_name.replace("Input", "Output")):
                    continue
                se = dev.Activate(IAudioSessionManager2._iid_, comtypes.CLSCTX_ALL, None).QueryInterface(
                    IAudioSessionManager2).GetSessionEnumerator()
                for j in range(se.GetCount()):
                    s = AudioSession(se.GetSession(j).QueryInterface(IAudioSessionControl2))
                    if s.ProcessId and s.State == 1:
                        proc = psutil.Process(s.ProcessId).name()
                        warnings.append(f"{proc} is recording {name}, so it hears Spotify unfiltered")
            except (comtypes.COMError, psutil.Error):
                continue
        return warnings

    # ---------- UI snapshot ----------
    def snapshot(self) -> dict:
        head, cursor = self.mix.head, self.play_cursor
        sh = self.shared
        now_mark, _ = self._song_position(cursor) if cursor is not None else (None, None)
        live = self.watcher.now_playing
        tape = []
        if cursor is not None:
            span_back, span_fwd = 8 * RATE, int(self.settings.delay * RATE)
            s0, s1 = max(0, cursor - span_back), min(head, cursor + span_fwd)
            f = np.arange(s0 // FRAME, s1 // FRAME)
            d = self.dec[f % len(self.dec)].astype(np.int16)
            d[f * FRAME >= self.final_sample] = 3
            level = self.mix_level[f % len(self.mix_level)]
            step = 5
            for i in range(0, len(f), step):
                tape.append([round((f[i] * FRAME - cursor) / RATE, 2), int(d[i:i + step].max()),
                             round(float(np.max(level[i:i + step])) if len(level) else 0.0, 4)])
        words = [{"t": round((w["sample"] - cursor) / RATE, 2), "text": w["text"], "swear": w["swear"],
                  "unsure": w["unsure"]} for w in list(sh.words)
                 if cursor is not None and -12 * RATE < w["sample"] - cursor < 2 * RATE]
        lyr = self.lyrics.get(now_mark.key) if now_mark else None
        return {
            "status": sh.status, "detail": sh.detail, "warnings": sh.warnings, "routed": self.routed,
            "heard": {"title": now_mark.title, "artist": now_mark.artist} if now_mark else None,
            "live": {"title": live.title, "artist": live.artist, "playing": live.playing} if live else None,
            "lyrics": (lyr or {}).get("status", "checking") if now_mark else None,
            "delay": self.settings.delay,
            "behind": round((head - self.final_sample) / RATE, 1) if cursor is not None else None,
            "tape": tape,
            "words": [dict(w, text=self.swears.censor(w["text"], True) if w["swear"] else w["text"]) for w in words],
            "events": [{"at": e.at, "kind": e.kind, "text": e.text, "track": e.track} for e in list(sh.events)[-12:]],
            "silenced": sh.silenced, "vocals_removed": round(sh.vocals_removed_s),
            "output": getattr(self, "output_name", ""), "output_missing": getattr(self, "output_missing", ""), "gpu": sh.model_device, "separation": sh.separation,
        }
