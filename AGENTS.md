# Clean Filter (Spotify profanity delay)

- Run: `Clean Filter.bat` (first run creates `.venv` and installs `requirements.txt`). Dev: `.venv\Scripts\python.exe app.py` (`--headless` = no window, `--attach` = don't open a window).
- UI: local server on 127.0.0.1:47391 (SSE `/events`), shown in an Edge `--app` window. Closing the window quits the app.
- Tests: `.venv\Scripts\python.exe -m unittest discover -s tests -v`
- Offline accuracy check of a song file (stop the app first, the GPU can't run two copies):
  1. `.venv\Scripts\python.exe tools\sim.py "<song.mp3>" out.wav` (runs the real engine, saves `out.wav.dec.npy`)
  2. `.venv\Scripts\python.exe tools\reference.py "<song.mp3>" orig` (6 independent transcriptions -> `tools/ref_orig.json`)
  3. `.venv\Scripts\python.exe tools\coverage.py out.wav.dec.npy tools\ref_orig.json 2` (lists swears that weren't silenced)
- How it works: Spotify's own output pref (`audio.device_selected`) points at VB-Audio `CABLE Input` (silent sink). `capture.py` grabs Spotify via process loopback, `vocals.py` (MDX ONNX, DirectML) splits vocals, `asr.py` (faster-whisper large-v3 + turbo with an explicit prompt, CUDA) finds swears, `engine.py` plays the cleaned audio `delay` s later. Unchecked audio is always silence.
- onnxruntime: faster-whisper pulls in CPU `onnxruntime`; it must be replaced by `onnxruntime-directml` (see the .bat).
- Muting Spotify's session also silences process-loopback capture, so routing (not muting) is what keeps raw audio off the speakers.
- Virtual mic: `Settings.mic_output` is a second output stream (`engine.Output`). It only plays while `mic_safe` (Spotify isn't playing into that cable, checked every second); picking a mic cable that is also Spotify's silent sink moves the sink to Steam Streaming Speakers and restarts Spotify.
