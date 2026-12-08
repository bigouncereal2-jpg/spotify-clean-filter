"""Clean Filter: a profanity delay for Spotify. Run with pythonw; the UI opens in an Edge app window."""
import json
import os
import subprocess
import sys
import threading
import time
import traceback
import winreg
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
STATIC = BASE / "static"
SETTINGS_FILE = BASE / "settings.json"
PORT = 47391
# Places Spotify can play where nobody hears it. Only used when no mic is listening to that device.
SILENT_OUTPUTS = ("CABLE Input (VB-Audio Virtual Cable)", "Speakers (Steam Streaming Speakers)", "Dummy Output (Voicemod)")
MIC_CABLE_WORDS = ("CABLE", "Voicemeeter", "VoiceMeeter")

if sys.stdout is None:  # pythonw has no console
    log = open(BASE / "cleanfilter.log", "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = log

import sounddevice as sd  # noqa: E402

import spotify_output  # noqa: E402
from engine import FilterEngine, Settings, same_device  # noqa: E402

TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css", ".js": "text/javascript",
         ".woff2": "font/woff2", ".svg": "image/svg+xml"}


def load_settings() -> tuple[Settings, dict]:
    raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8")) if SETTINGS_FILE.exists() else {}
    known = {k: v for k, v in raw.items() if k in Settings.__dataclass_fields__}
    return Settings(**known), raw


def wasapi_outputs() -> list:
    apis = sd.query_hostapis()
    wasapi = next((i for i, a in enumerate(apis) if a["name"] == "Windows WASAPI"), None)
    return sorted({d["name"] for d in sd.query_devices() if d["hostapi"] == wasapi and d["max_output_channels"] >= 2})


def render_device(name: str):
    from pycaw.utils import AudioUtilities
    col = AudioUtilities.GetDeviceEnumerator().EnumAudioEndpoints(0, 1)
    for i in range(col.GetCount()):
        d = AudioUtilities.CreateDevice(col.Item(i))
        if d.FriendlyName == name:
            return d
    return None


def pick_silent_output(avoid: str) -> str | None:
    """A silent place for Spotify that isn't part of the mic cable."""
    return next((n for n in SILENT_OUTPUTS if not same_device(n, avoid) and render_device(n)), None)


class App:
    def __init__(self, headless: bool):
        self.headless = headless
        self.settings, raw = load_settings()
        self.original_device = raw.get("original_device") or spotify_output.device_before_filter()
        current = spotify_output.selected_device()
        if current and not any(same_device(current.get("name", ""), n) for n in SILENT_OUTPUTS):
            self.original_device = current  # remember where Spotify used to play
        if not self.settings.output_device:
            self.settings.output_device = (self.original_device or {}).get("name", "")
        self.save()
        self.engine = FilterEngine(BASE, self.settings)
        self.busy = ""
        self.error = ""
        self.clients, self.had_client, self.last_seen = 0, False, time.monotonic()
        self.refresh_devices()

    def refresh_devices(self):
        names = wasapi_outputs()
        self.mic_devices = [n for n in names if any(w in n for w in MIC_CABLE_WORDS)]
        self.devices = [n for n in names if n not in self.mic_devices and not any(same_device(n, x) for x in SILENT_OUTPUTS)]
        self.sink_present = render_device(self.settings.sink) is not None

    def save(self):
        data = asdict(self.settings)
        data["original_device"] = self.original_device
        SETTINGS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def state(self) -> dict:
        snap = self.engine.snapshot()
        snap.update(settings=asdict(self.settings), devices=self.devices, mic_devices=self.mic_devices,
                    busy=self.busy, app_error=self.error,
                    original=(self.original_device or {}).get("name"), sink_present=self.sink_present)
        return snap

    def update_settings(self, changes: dict):
        reopen = any(k in changes and changes[k] != getattr(self.settings, k) for k in ("output_device", "mic_output"))
        for k, v in changes.items():
            if k in Settings.__dataclass_fields__ and k != "sink":
                setattr(self.settings, k, type(getattr(self.settings, k))(v))
        mic = self.settings.mic_output
        if mic and same_device(mic, self.settings.sink):
            # Spotify plays into this cable right now; it has to move or the mic would carry it unfiltered
            new_sink = pick_silent_output(mic)
            if new_sink is None:
                self.settings.mic_output = ""
                self.error = "There's no other silent output for Spotify, so this cable can't be used as a mic"
            else:
                self.settings.sink = new_sink
                self.sink_present = True
                self.action("route")
        self.save()
        if reopen:
            self.engine.open_outputs()

    def _background(self, label: str, fn):
        if self.busy:
            return
        self.busy, self.error = label, ""

        def run():
            try:
                fn()
            except Exception as e:
                self.error = str(e)
                traceback.print_exc()
            finally:
                self.busy = ""
        threading.Thread(target=run, daemon=True).start()

    def action(self, name: str):
        if name == "route":
            def route():
                import comtypes
                comtypes.CoInitialize()
                sink = render_device(self.settings.sink)
                if sink is None:
                    raise RuntimeError(f"{self.settings.sink} isn't available")
                spotify_output.set_spotify_output(spotify_output.device_entry(sink.id, sink.FriendlyName), resume=True)
            self._background("Restarting Spotify so it plays through the filter", route)
        elif name == "restore":
            entry = self.original_device
            self._background("Restarting Spotify on your speakers",
                             lambda: spotify_output.set_spotify_output(entry, resume=True))
        elif name == "edit_words":
            os.startfile(BASE / "words.txt")
        elif name == "refresh_devices":
            self.refresh_devices()


class Handler(BaseHTTPRequestHandler):
    app: App = None

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/events":
            return self._events()
        rel = "index.html" if self.path in ("/", "") else self.path.lstrip("/").split("?")[0]
        file = (STATIC / rel).resolve()
        if STATIC not in file.parents or not file.is_file():
            return self.send_error(404)
        body = file.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", TYPES.get(file.suffix, "application/octet-stream"))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        import comtypes
        comtypes.CoInitialize()  # settings and actions look up audio devices from this thread
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.path == "/api/settings":
            self.app.update_settings(body)
        elif self.path == "/api/action":
            self.app.action(body.get("action", ""))
        else:
            return self.send_error(404)
        self.send_response(204)
        self.end_headers()

    def _events(self):
        app = self.app
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        app.clients += 1
        app.had_client = True
        try:
            while True:
                self.wfile.write(f"data: {json.dumps(app.state())}\n\n".encode())
                self.wfile.flush()
                time.sleep(0.1)
        except OSError:
            pass
        except Exception:
            traceback.print_exc()
        finally:
            app.clients -= 1
            app.last_seen = time.monotonic()


def edge_path() -> str | None:
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            return winreg.QueryValue(root, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe")
        except OSError:
            continue
    return None


def open_window():
    url = f"http://127.0.0.1:{PORT}/"
    edge = edge_path()
    if not edge:
        import webbrowser
        webbrowser.open(url)
        return
    profile = Path(os.environ.get("LOCALAPPDATA", BASE)) / "CleanFilter" / "window"
    subprocess.Popen([edge, f"--app={url}", f"--user-data-dir={profile}", "--window-size=1240,860",
                      "--no-first-run", "--no-default-browser-check", "--disable-background-timer-throttling",
                      "--disable-renderer-backgrounding", "--disable-features=CalculateNativeWinOcclusion,Translate"])


def main():
    headless = "--headless" in sys.argv
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:  # already running: just show its window
        open_window()
        return
    app = App(headless)
    Handler.app = app
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    app.engine.start()
    if not headless and "--attach" not in sys.argv:  # --attach: a window from a previous run reconnects by itself
        open_window()
    try:
        while True:
            time.sleep(1)
            if not headless and app.had_client and app.clients == 0 and time.monotonic() - app.last_seen > 5:
                break  # window closed
    except KeyboardInterrupt:
        pass
    app.engine.stop()
    server.shutdown()


if __name__ == "__main__":
    main()
