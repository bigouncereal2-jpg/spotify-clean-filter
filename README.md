# Clean Filter

A profanity delay for the Spotify desktop app on Windows. It plays Spotify a few seconds late and cuts the swears out first, so music in the background doesn't get picked up by a voice chat mic (made for Roblox voice chat).

It listens to the audio itself, so it also works on unreleased songs and local files that have no lyrics online.

## How it works

1. Spotify is set to play into VB-Audio Virtual Cable, a silent output nothing listens to.
2. Clean Filter captures Spotify's audio directly (Windows process loopback).
3. An MDX-Net model (UVR `Kim_Vocal_2`) splits the vocals from the beat.
4. Two speech recognition passes run on the vocals (faster-whisper `large-v3`, plus `large-v3-turbo` primed for explicit lyrics). Synced lyrics from LRCLIB are used as an extra check when they exist.
5. The cleaned audio plays on your speakers after the delay (14 s by default):
   - a swear: the vocals are removed and the beat keeps playing with the speech range filtered out, or everything goes silent (your choice)
   - strict mode: singing it can't make out clearly gets its vocals removed
   - audio that hasn't been fully checked yet is never played

No automatic filter is perfect. Speech recognition can still mishear a word with full confidence. If a single swear would be a problem, use headphones or push-to-talk so the mic can't hear the music at all.

## Requirements

- Windows 10 2004 or newer, Spotify desktop app
- [VB-Audio Virtual Cable](https://vb-audio.com/Cable/)
- An NVIDIA GPU for speech recognition (it falls back to CPU, which is too slow for real time)
- Python 3.12 and about 6 GB of disk for the models

## Setup

1. Install VB-Audio Virtual Cable and restart.
2. Double-click `Clean Filter.bat`. The first run creates `.venv`, installs `requirements.txt` and downloads the models.
3. In the app, click "Route Spotify through the filter". This restarts Spotify once with its output set to `CABLE Input` (a backup of Spotify's settings is saved as `prefs.cleanfilter-backup`).

While Spotify points at the cable it is silent unless Clean Filter is running. "Stop filtering" in the app puts Spotify back on your speakers. Don't pick `CABLE Output` as your mic while Spotify itself plays into the cable: that would hear Spotify unfiltered (the app warns if something records it). Use the Virtual mic setting below instead, which moves Spotify off the cable first.

## Virtual mic

Under "Virtual mic", pick `CABLE Input (VB-Audio Virtual Cable)` to also send the filtered music into the cable, then choose `CABLE Output` as your microphone in Roblox. The mic carries only the filtered music (not your voice), at its own volume, while the speakers keep playing too.

Because Spotify itself must never play into that cable, Clean Filter first moves Spotify's silent output to `Steam Streaming Speakers` (or Voicemod's dummy output) and restarts Spotify once. The mic stays silent until Spotify is provably off the cable.

## Word list

`words.txt` lists what gets cut. `word` matches exactly, `word*` matches the start, `*word*` matches inside a word, `!word` is never cut. Words under `[mild]` are only cut when "Mild words too" is on. Text already censored in lyrics (`f*ck`) always counts.

## Development

```
.venv\Scripts\python.exe app.py --headless       # no window, UI at http://127.0.0.1:47391
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Check a song file offline (stop the app first, the GPU can't run two copies):

```
.venv\Scripts\python.exe tools\sim.py "song.mp3" out.wav
.venv\Scripts\python.exe tools\reference.py "song.mp3" orig
.venv\Scripts\python.exe tools\coverage.py out.wav.dec.npy tools\ref_orig.json 2
```

The UI uses the Geist fonts (SIL Open Font License, see `static/fonts/OFL.txt`).
