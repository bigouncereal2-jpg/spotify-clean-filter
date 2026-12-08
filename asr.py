"""Speech recognition on song audio (faster-whisper), used to find swears the lyrics don't know about."""
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np


def _add_cuda_dlls():
    base = Path(sys.prefix) / "Lib" / "site-packages" / "nvidia"
    for sub in ("cublas", "cudnn", "cuda_nvrtc"):
        p = base / sub / "bin"
        if p.is_dir():
            os.add_dll_directory(str(p))
            os.environ["PATH"] = str(p) + os.pathsep + os.environ.get("PATH", "")


_add_cuda_dlls()

from faster_whisper import WhisperModel  # noqa: E402

_FIR = {}
# Second, "expect explicit lyrics" pass: it catches swears the plain pass mishears (and errs toward hearing swears)
EXPLICIT_PROMPT = "Uncensored explicit rap lyrics: fuck, shit, bitch, nigga, pussy, dick, hoe, molested, ass."


def to_16k_mono(x: np.ndarray, rate: int = 44100) -> np.ndarray:
    """(frames, channels) float32 at `rate` -> 16 kHz mono float32 (low-pass, then interpolate)."""
    mono = (x.mean(axis=1) if x.ndim == 2 else x).astype(np.float32)
    if rate not in _FIR:
        n = np.arange(95) - 47
        fc = 7200 / rate
        h = np.sinc(2 * fc * n) * 2 * fc * np.hamming(95)
        _FIR[rate] = (h / h.sum()).astype(np.float32)
    filtered = np.convolve(mono, _FIR[rate], mode="same")
    t_out = np.arange(int(len(mono) * 16000 / rate)) * (rate / 16000)
    return np.interp(t_out, np.arange(len(mono)), filtered).astype(np.float32)


@dataclass
class HeardWord:
    text: str
    start: float
    end: float
    prob: float


class Recognizer:
    def __init__(self, model: str = "large-v3-turbo", models_dir: Path | None = None):
        kwargs = {"download_root": str(models_dir)} if models_dir else {}
        try:
            self.model = WhisperModel(model, device="cuda", compute_type="int8_float16", **kwargs)
            self.device = "cuda"
        except (RuntimeError, ValueError):
            self.model = WhisperModel(model, device="cpu", compute_type="int8", **kwargs)
            self.device = "cpu"

    def words(self, audio16k: np.ndarray, prompt: str | None = None) -> list:
        segments, _ = self.model.transcribe(
            audio16k, language="en", beam_size=5, word_timestamps=True, vad_filter=False,
            condition_on_previous_text=False, initial_prompt=prompt, without_timestamps=False,
        )
        return [HeardWord(w.word.strip(), float(w.start), float(w.end), float(w.probability))
                for seg in segments for w in (seg.words or []) if w.word.strip()]
