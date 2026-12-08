"""Vocal isolation with an MDX-Net model (UVR Kim_Vocal_2), so speech recognition hears the words, not the beat."""
from pathlib import Path

import numpy as np
import onnxruntime as ort

RATE = 44100
N_FFT, HOP, DIM_F, DIM_T = 7680, 1024, 3072, 256
CHUNK = HOP * (DIM_T - 1)  # samples per model call (~5.9 s)
_WINDOW = (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(N_FFT) / N_FFT)).astype(np.float32)  # periodic hann
_PAD = N_FFT // 2
_FRAME_IDX = np.arange(N_FFT)[None, :] + HOP * np.arange(DIM_T)[:, None]


def _stft(x: np.ndarray) -> np.ndarray:
    """(2, CHUNK) -> model input (4, DIM_F, DIM_T), matching torch.stft(center=True, reflect)."""
    xp = np.pad(x, ((0, 0), (_PAD, _PAD)), mode="reflect")
    spec = np.fft.rfft(xp[:, _FRAME_IDX] * _WINDOW, axis=-1)[:, :, :DIM_F]  # (2, T, F)
    spec = spec.transpose(0, 2, 1)
    return np.stack([spec[0].real, spec[0].imag, spec[1].real, spec[1].imag]).astype(np.float32)


def _istft(m: np.ndarray) -> np.ndarray:
    """Model output (4, DIM_F, DIM_T) -> (2, CHUNK)."""
    n_bins = N_FFT // 2 + 1
    spec = np.zeros((2, n_bins, DIM_T), np.complex64)
    spec[0, :DIM_F] = m[0] + 1j * m[1]
    spec[1, :DIM_F] = m[2] + 1j * m[3]
    frames = np.fft.irfft(spec.transpose(0, 2, 1), n=N_FFT, axis=-1) * _WINDOW  # (2, T, N_FFT)
    out_len = N_FFT + HOP * (DIM_T - 1)
    y, wsum = np.zeros((2, out_len), np.float32), np.zeros(out_len, np.float32)
    for t in range(DIM_T):
        y[:, t * HOP:t * HOP + N_FFT] += frames[:, t]
        wsum[t * HOP:t * HOP + N_FFT] += _WINDOW ** 2
    return (y / np.maximum(wsum, 1e-8))[:, _PAD:_PAD + CHUNK]


def speech_band_cut(x: np.ndarray, depth_db: float = 30.0) -> np.ndarray:
    """Turn the 250 Hz - 9 kHz band (where words are understood) down by depth_db. Keeps bass and cymbals."""
    spec = np.fft.rfft(x, axis=0)
    f = np.fft.rfftfreq(len(x), 1 / RATE)
    floor = 10 ** (-depth_db / 20)

    def ramp(lo, hi):  # 0 below lo, 1 above hi, cosine in between
        return np.clip(0.5 - 0.5 * np.cos(np.pi * np.clip((f - lo) / (hi - lo), 0, 1)), 0, 1)
    inside = ramp(150, 250) * (1 - ramp(9000, 11000))
    gain = 1 - inside * (1 - floor)
    return np.fft.irfft(spec * gain[:, None], n=len(x), axis=0).astype(np.float32)


class VocalIsolator:
    def __init__(self, model_path: Path):
        opts = ort.SessionOptions()
        opts.log_severity_level = 3
        providers = [p for p in ("DmlExecutionProvider", "CUDAExecutionProvider") if p in ort.get_available_providers()]
        self.session = ort.InferenceSession(str(model_path), opts, providers=providers + ["CPUExecutionProvider"])
        self.provider = self.session.get_providers()[0]

    def separate_chunk(self, stereo: np.ndarray) -> np.ndarray:
        """(CHUNK, 2) float32 at 44.1 kHz -> vocals (CHUNK, 2)."""
        spec = _stft(stereo.T)[None]
        out = self.session.run(None, {"input": spec})[0][0]
        return _istft(out).T

    def separate(self, stereo: np.ndarray, margin: int = RATE // 2) -> np.ndarray:
        """Any length (n, 2). Chunks overlap by `margin` on each side and only the centres are kept."""
        n, step = len(stereo), CHUNK - 2 * margin
        padded = np.pad(stereo, ((margin, CHUNK), (0, 0)))
        out = np.zeros_like(stereo)
        for start in range(0, n, step):
            piece = self.separate_chunk(padded[start:start + CHUNK])
            keep = min(step, n - start)
            out[start:start + keep] = piece[margin:margin + keep]
        return out
