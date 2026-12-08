"""Capture the audio of one process tree (Spotify) with Windows process loopback (Win10 2004+)."""
import ctypes
import threading
from ctypes import POINTER, byref, c_int, c_uint64, c_void_p, wintypes

import comtypes
import numpy as np
from comtypes import COMMETHOD, GUID, HRESULT, IUnknown
from pycaw.api.audioclient import IAudioClient
from pycaw.api.audioclient.depend import WAVEFORMATEX

VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK = "VAD\\Process_Loopback"
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM = 0x80000000
AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY = 0x08000000
AUDCLNT_BUFFERFLAGS_SILENT = 0x2
WAVE_FORMAT_IEEE_FLOAT = 3
VT_BLOB = 65


class AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS(ctypes.Structure):
    _fields_ = [("TargetProcessId", wintypes.DWORD), ("ProcessLoopbackMode", c_int)]


class AUDIOCLIENT_ACTIVATION_PARAMS(ctypes.Structure):
    _fields_ = [("ActivationType", c_int), ("ProcessLoopbackParams", AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS)]


class _BLOB(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.ULONG), ("pBlobData", c_void_p)]


class PROPVARIANT(ctypes.Structure):
    _fields_ = [("vt", wintypes.USHORT), ("r1", wintypes.WORD), ("r2", wintypes.WORD),
                ("r3", wintypes.WORD), ("blob", _BLOB)]


class IActivateAudioInterfaceAsyncOperation(IUnknown):
    _iid_ = GUID("{72A22D78-CDE4-431D-B8CC-843A71199B6D}")
    _methods_ = [COMMETHOD([], HRESULT, "GetActivateResult",
                           (["out"], POINTER(HRESULT), "activateResult"),
                           (["out"], POINTER(POINTER(IUnknown)), "activatedInterface"))]


class IActivateAudioInterfaceCompletionHandler(IUnknown):
    _iid_ = GUID("{41D949AB-9862-444A-80F6-C261334DA5EB}")
    _methods_ = [COMMETHOD([], HRESULT, "ActivateCompleted",
                           (["in"], POINTER(IActivateAudioInterfaceAsyncOperation), "activateOperation"))]


class IAgileObject(IUnknown):
    _iid_ = GUID("{94ea2b94-e9cc-49e0-c0ff-ee64ca8f5b90}")
    _methods_ = []


class IAudioCaptureClient(IUnknown):
    _iid_ = GUID("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetBuffer",
                  (["out"], POINTER(POINTER(ctypes.c_byte)), "ppData"),
                  (["out"], POINTER(wintypes.UINT), "pNumFramesToRead"),
                  (["out"], POINTER(wintypes.DWORD), "pdwFlags"),
                  (["out"], POINTER(c_uint64), "pu64DevicePosition"),
                  (["out"], POINTER(c_uint64), "pu64QPCPosition")),
        COMMETHOD([], HRESULT, "ReleaseBuffer", (["in"], wintypes.UINT, "NumFramesRead")),
        COMMETHOD([], HRESULT, "GetNextPacketSize", (["out"], POINTER(wintypes.UINT), "pNumFramesInNextPacket")),
    ]


class _Completion(comtypes.COMObject):
    _com_interfaces_ = [IActivateAudioInterfaceCompletionHandler, IAgileObject]

    def __init__(self):
        super().__init__()
        self.done = threading.Event()

    def ActivateCompleted(self, operation):
        self.done.set()
        return 0


_mmdevapi = ctypes.WinDLL("Mmdevapi.dll")
_ActivateAudioInterfaceAsync = _mmdevapi.ActivateAudioInterfaceAsync
_ActivateAudioInterfaceAsync.restype = HRESULT
_ActivateAudioInterfaceAsync.argtypes = [wintypes.LPCWSTR, POINTER(GUID), POINTER(PROPVARIANT),
                                         POINTER(IActivateAudioInterfaceCompletionHandler),
                                         POINTER(POINTER(IActivateAudioInterfaceAsyncOperation))]


class ProcessLoopback:
    """Float32 stereo capture of a process tree. Call from one thread; read() returns new frames."""

    def __init__(self, pid: int, rate: int = 44100, channels: int = 2):
        self.rate, self.channels = rate, channels
        params = AUDIOCLIENT_ACTIVATION_PARAMS(1, AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS(pid, 0))
        self._params = params
        pv = PROPVARIANT(vt=VT_BLOB)
        pv.blob.cbSize = ctypes.sizeof(params)
        pv.blob.pBlobData = ctypes.cast(byref(params), c_void_p)
        handler = _Completion()
        op = POINTER(IActivateAudioInterfaceAsyncOperation)()
        _ActivateAudioInterfaceAsync(VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK, byref(IAudioClient._iid_), byref(pv),
                                     handler.QueryInterface(IActivateAudioInterfaceCompletionHandler), byref(op))
        if not handler.done.wait(5):
            raise RuntimeError("Process loopback activation timed out")
        hr, unk = op.GetActivateResult()
        if hr != 0:
            raise OSError(hr, "Process loopback activation failed")
        self.client = unk.QueryInterface(IAudioClient)
        fmt = WAVEFORMATEX(WAVE_FORMAT_IEEE_FLOAT, channels, rate, rate * channels * 4, channels * 4, 32, 0)
        flags = AUDCLNT_STREAMFLAGS_LOOPBACK | AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY
        self.client.Initialize(0, flags, 10_000_000, 0, byref(fmt), None)
        unk2 = self.client.GetService(byref(IAudioCaptureClient._iid_))
        self.capture = unk2.QueryInterface(IAudioCaptureClient)
        self._handler, self._op = handler, op

    def start(self):
        self.client.Start()

    def stop(self):
        try:
            self.client.Stop()
        except comtypes.COMError:
            pass

    def read(self) -> np.ndarray:
        chunks = []
        while self.capture.GetNextPacketSize() > 0:
            data, frames, flags, _, _ = self.capture.GetBuffer()
            if frames:
                if flags & AUDCLNT_BUFFERFLAGS_SILENT:
                    chunks.append(np.zeros((frames, self.channels), np.float32))
                else:
                    buf = ctypes.string_at(data, frames * self.channels * 4)
                    chunks.append(np.frombuffer(buf, np.float32).reshape(frames, self.channels).copy())
            self.capture.ReleaseBuffer(frames)
        return np.concatenate(chunks) if chunks else np.zeros((0, self.channels), np.float32)
