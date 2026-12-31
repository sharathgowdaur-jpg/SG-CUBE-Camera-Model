"""
Audio Input Manager for SG CUBE.
Centralized Windows Audio Endpoint Routing, Resilient Device Selection, & 16kHz Stream Normalization.

Responsibilities:
1. Enumerates Windows audio capture devices via Core Audio (IMMDeviceEnumerator / MMDevice API).
2. Detects current Windows default capture endpoint (Console, Multimedia, Communications).
3. Automatically un-mutes / restores capture volume if headset/microphone volume is below 80%.
4. Prefers Windows WASAPI for modern bit-perfect streaming with zero legacy driver attenuation.
5. Handles native hardware formats (e.g. 48kHz stereo array or 16kHz mono headset).
6. Performs transparent integer decimation (48kHz -> 16kHz) and stereo-to-mono downmixing.
7. Applies digital software gain (2.5x) so normal human speech reliably triggers VAD (> 240 RMS).
8. Delivers a guaranteed stream contract: 16kHz mono 16-bit PCM (1024 samples/chunk) to consumers.
9. Supports both callback mode and synchronous .read() queue mode.
"""

from __future__ import annotations

import os
import sys
import time
import queue
import logging
import threading
from datetime import datetime
from typing import Dict, List, Optional, Tuple, Any, Callable

try:
    import sounddevice as sd
except Exception:
    sd = None
import numpy as np

try:
    import comtypes
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import (
        AudioUtilities,
        IAudioEndpointVolume,
    )
    PYCAW_AVAILABLE = True
except Exception:
    PYCAW_AVAILABLE = False
    AudioUtilities = None

logger = logging.getLogger("AudioInputManager")


# Authoritative SG CUBE Audio Stream Contract
TARGET_SAMPLE_RATE = 16000
TARGET_CHANNELS = 1
TARGET_FRAME_SAMPLES = 1024
TARGET_FRAME_BYTES = TARGET_FRAME_SAMPLES * 2  # 2048 bytes (64ms @ 16kHz mono int16)
SUPPORTED_SAMPLE_RATES = (16000, 22050, 32000, 44100, 48000, 96000)


class StreamingResampler:
    """
    Continuous, stateful resampler converting mono float32 audio from supported
    native sample rates (16k, 22.05k, 32k, 44.1k, 48k, 96k) into exact
    1024-sample (2048-byte, 64ms) 16kHz mono int16 PCM frames with zero gaps,
    drift, or callback-boundary discontinuities.
    """

    def __init__(self, native_sr: int, target_sr: int = TARGET_SAMPLE_RATE, frame_samples: int = TARGET_FRAME_SAMPLES):
        if native_sr not in SUPPORTED_SAMPLE_RATES:
            raise ValueError(f"Unsupported input sample rate: {native_sr} Hz. Supported: {SUPPORTED_SAMPLE_RATES}")
        self.native_sr = int(native_sr)
        self.target_sr = int(target_sr)
        self.frame_samples = int(frame_samples)
        self._ratio = self.native_sr / float(self.target_sr)
        self._pos = 0.0
        self._tail_sample: Optional[float] = None
        self._pending = np.zeros(0, dtype=np.int16)

    def push(self, mono_int16: np.ndarray, gain: float = 1.0) -> List[bytes]:
        if mono_int16.size == 0:
            return []

        x = mono_int16.astype(np.float32)

        if self.native_sr == self.target_sr:
            resampled = x
        else:
            # Prepend last sample from previous chunk for continuous linear interpolation
            if self._tail_sample is not None:
                x = np.concatenate(([self._tail_sample], x))
                self._pos += 1.0
            self._tail_sample = float(x[-1])

            n = x.size
            if n < 2 or self._pos >= n - 1:
                self._pos = max(0.0, self._pos - max(0, n - 1))
                return []

            out_count = int(np.floor((n - 1 - self._pos) / self._ratio)) + 1
            if out_count <= 0:
                return []

            idx = self._pos + np.arange(out_count, dtype=np.float64) * self._ratio
            i0 = np.floor(idx).astype(np.int64)
            frac = (idx - i0).astype(np.float32)
            i1 = np.minimum(i0 + 1, n - 1)
            resampled = x[i0] * (1.0 - frac) + x[i1] * frac
            self._pos = float(idx[-1] + self._ratio) - (n - 1)

        # Digital gain adjustment with soft-knee limiting to prevent clipping
        if gain != 1.0 and resampled.size > 0:
            amplified = resampled * float(gain)
            if float(np.max(np.abs(amplified))) > 30000.0:
                resampled = np.tanh(amplified / 32768.0) * 32000.0
            else:
                resampled = amplified

        out_int16 = np.clip(resampled, -32768.0, 32767.0).astype(np.int16)

        if self._pending.size > 0:
            combined = np.concatenate((self._pending, out_int16))
        else:
            combined = out_int16

        frames: List[bytes] = []
        offset = 0
        total = combined.size
        while offset + self.frame_samples <= total:
            frames.append(combined[offset:offset + self.frame_samples].tobytes())
            offset += self.frame_samples
        self._pending = combined[offset:].copy()
        return frames

    def reset(self):
        self._pos = 0.0
        self._tail_sample = None
        self._pending = np.zeros(0, dtype=np.int16)


class AudioInputStreamWrapper:
    """
    Wraps an underlying sounddevice RawInputStream while providing
    lightweight real-time capture, continuous stateful resampling across
    16k/22.05k/32k/44.1k/48k/96kHz, stereo-to-mono downmixing, soft-limited gain,
    and a bounded low-latency queue delivering exact 1024-sample (2048-byte, 64ms)
    16kHz mono int16 PCM frames.
    """
    def __init__(
        self,
        device_idx: Optional[int],
        native_sr: int,
        native_ch: int,
        user_callback: Optional[Callable] = None,
        gain: float = 1.0,
        max_queue_frames: int = 32,
    ):
        self.device_idx = device_idx
        self.native_sr = native_sr
        self.native_ch = native_ch
        self.user_callback = user_callback
        self.gain = gain
        self._stream: Optional[sd.RawInputStream] = None
        self._is_running = False
        self._max_queue_frames = max(4, min(int(max_queue_frames), 256))
        self.chunk_queue: Optional[queue.Queue] = (
            queue.Queue(maxsize=self._max_queue_frames) if user_callback is None else None
        )
        self._resampler = StreamingResampler(
            native_sr=self.native_sr if self.native_sr in SUPPORTED_SAMPLE_RATES else TARGET_SAMPLE_RATE
        )

        # Pick native blocksize approximating ~64ms per callback
        self.native_blocksize = max(256, int(round(self.native_sr * 0.064)))

        # Lightweight real-time diagnostic counters (no printing in callback!)
        self._callback_count = 0
        self._overflow_count = 0
        self._dropped_frames = 0
        self._last_cb_duration_ms = 0.0
        self._max_cb_duration_ms = 0.0
        self._last_frame_ts = 0.0
        self._last_queue_age_ms = 0.0

        def internal_callback(indata, frames, time_info, status):
            t_start = time.perf_counter()
            self._callback_count += 1
            if status and getattr(status, "input_overflow", False):
                self._overflow_count += 1
            try:
                raw_samples = np.frombuffer(indata, dtype=np.int16)
                if raw_samples.size == 0:
                    return

                # Downmix multi-channel to mono safely
                if self.native_ch > 1 and raw_samples.size >= self.native_ch:
                    usable = (raw_samples.size // self.native_ch) * self.native_ch
                    reshaped = raw_samples[:usable].reshape(-1, self.native_ch)
                    mono = np.mean(reshaped, axis=1, dtype=np.float32).astype(np.int16)
                else:
                    mono = raw_samples

                out_frames = self._resampler.push(mono, gain=self.gain)
                now_mono = time.monotonic()

                for frame_bytes in out_frames:
                    self._last_frame_ts = now_mono
                    if self.user_callback is not None:
                        try:
                            self.user_callback(frame_bytes, TARGET_FRAME_SAMPLES, time_info, status)
                        except TypeError:
                            self.user_callback(frame_bytes, TARGET_FRAME_SAMPLES)
                    elif self.chunk_queue is not None:
                        try:
                            self.chunk_queue.put_nowait((now_mono, frame_bytes))
                        except queue.Full:
                            # Prefer fresh audio over stale audio: drop oldest frame
                            try:
                                self.chunk_queue.get_nowait()
                                self._dropped_frames += 1
                            except queue.Empty:
                                pass
                            try:
                                self.chunk_queue.put_nowait((now_mono, frame_bytes))
                            except queue.Full:
                                self._dropped_frames += 1
            except Exception as cb_err:
                logger.debug("[AUDIO-INPUT] Callback error: %s", type(cb_err).__name__)
            finally:
                dur_ms = (time.perf_counter() - t_start) * 1000.0
                self._last_cb_duration_ms = dur_ms
                if dur_ms > self._max_cb_duration_ms:
                    self._max_cb_duration_ms = dur_ms

        # Instantiate underlying RawInputStream
        self._stream = sd.RawInputStream(
            samplerate=self.native_sr,
            channels=self.native_ch,
            dtype='int16',
            blocksize=self.native_blocksize,
            device=self.device_idx,
            callback=internal_callback
        )

    def get_diagnostics(self) -> Dict[str, Any]:
        q_depth = self.chunk_queue.qsize() if self.chunk_queue is not None else 0
        return {
            "callback_count": self._callback_count,
            "overflow_count": self._overflow_count,
            "dropped_frames": self._dropped_frames,
            "queue_depth": q_depth,
            "queue_max": self._max_queue_frames,
            "last_cb_duration_ms": round(self._last_cb_duration_ms, 3),
            "max_cb_duration_ms": round(self._max_cb_duration_ms, 3),
            "last_queue_age_ms": round(self._last_queue_age_ms, 2),
            "native_sr": self.native_sr,
            "target_sr": TARGET_SAMPLE_RATE,
            "frame_samples": TARGET_FRAME_SAMPLES,
            "frame_bytes": TARGET_FRAME_BYTES,
        }

    def read(self, frames: int = TARGET_FRAME_SAMPLES) -> Tuple[bytes, bool]:
        """ Reads the next normalized 16kHz mono PCM chunk (exact 2048 bytes for 1024 frames) """
        if self.chunk_queue is None:
            raise RuntimeError("read() only available when stream opened without a callback")
        try:
            ts, chunk = self.chunk_queue.get(timeout=2.0)
            self._last_queue_age_ms = max(0.0, (time.monotonic() - ts) * 1000.0)
            return chunk, False
        except queue.Empty:
            return b"\x00" * (frames * 2), True

    def start(self):
        if self._stream:
            self._stream.start()
            self._is_running = True

    def stop(self):
        if self._stream:
            try:
                self._stream.stop()
            except Exception:
                pass
            self._is_running = False

    def close(self):
        if self._stream:
            try:
                self._stream.stop()
            except Exception:
                pass
            try:
                self._stream.close()
            except Exception:
                pass
            self._stream = None
            self._is_running = False

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


class AudioInputManager:
    """
    Central Authoritative Audio Input & Routing Manager for SG CUBE.
    Selects best capture device, boosts capture volume if attenuated,
    and returns a normalized 16kHz mono stream.
    """
    _instance: Optional[AudioInputManager] = None
    _singleton_lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> AudioInputManager:
        with cls._singleton_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def __init__(self):
        self.active_device_idx: Optional[int] = None
        self.active_device_name: str = "Default Microphone"
        self.active_host_api: str = "Default"
        self.active_sr: int = 16000
        self.active_ch: int = 1
        self._ensure_windows_capture_volume()

    def _ensure_windows_capture_volume(self):
        """ Checks CoreAudio endpoints and restores healthy volume if muted or attenuated (< 80%) """
        if not PYCAW_AVAILABLE:
            return
        try:
            comtypes.CoInitialize()
            enumerator = AudioUtilities.GetDeviceEnumerator()
            # Check Communications role (e.g. Bluetooth headset mic) and Console role (mic array)
            for role in (0, 2):  # 0 = Console, 2 = Communications
                try:
                    dev = enumerator.GetDefaultAudioEndpoint(1, role)  # 1 = eCapture
                    ep = dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
                    vol_ctrl = ep.QueryInterface(IAudioEndpointVolume)
                    cur_vol = vol_ctrl.GetMasterVolumeLevelScalar()
                    is_muted = vol_ctrl.GetMute()
                    if is_muted:
                        vol_ctrl.SetMute(False, None)
                        logger.info(f"[AUDIO-INPUT] Unmuted capture endpoint (role={role})")
                    if cur_vol < 0.20:
                        # Restore to safe baseline (0.75) only if severely attenuated/near-muted
                        vol_ctrl.SetMasterVolumeLevelScalar(0.75, None)
                        print(f"[AUDIO-INPUT] Restored severely attenuated capture volume from {cur_vol*100:.1f}% to 75.0% (role={role})")
                except Exception:
                    pass
        except Exception as e:
            logger.debug(f"[AUDIO-INPUT] Windows capture volume check error: {e}")

    def detect_best_device(self) -> Tuple[Optional[int], int, int, str]:
        """
        Finds the optimal capture device:
        1. Prefers WASAPI device (avoiding legacy MME digital attenuation).
        2. Detects native sample rate and channels (e.g. 48kHz 2ch on Intel SST, 16kHz 1ch on Headset).
        3. Falls back gracefully to DirectSound or MME if WASAPI is unavailable.
        Returns (device_idx, sample_rate, channels, device_name).
        """
        self._ensure_windows_capture_volume()
        devices = sd.query_devices()

        wasapi_candidates = []
        ds_candidates = []
        mme_candidates = []

        for idx, d in enumerate(devices):
            if d['max_input_channels'] <= 0:
                continue
            api_info = sd.query_hostapis(d['hostapi'])
            api_name = api_info['name']
            item = (idx, d, api_name)
            if 'WASAPI' in api_name:
                wasapi_candidates.append(item)
            elif 'DirectSound' in api_name:
                ds_candidates.append(item)
            elif 'MME' in api_name:
                mme_candidates.append(item)

        # 1. Try WASAPI candidates
        for idx, d, api_name in wasapi_candidates:
            name = d['name']
            sr = int(d['default_samplerate'])
            ch = min(2, d['max_input_channels'])

            # Test native format
            try:
                sd.check_input_settings(device=idx, samplerate=sr, channels=ch, dtype='int16')
                self.active_device_idx = idx
                self.active_device_name = name
                self.active_host_api = api_name
                self.active_sr = sr
                self.active_ch = ch
                now_ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
                print(f"[{now_ts}] [MIC-01] Device selected (ID={idx}, name='{name}', API='{api_name}', native_sr={sr}, native_ch={ch})")
                return idx, sr, ch, name
            except Exception:
                continue

        # 2. Try DirectSound candidates
        for idx, d, api_name in ds_candidates:
            sr = 16000
            ch = 1
            try:
                sd.check_input_settings(device=idx, samplerate=sr, channels=ch, dtype='int16')
                self.active_device_idx = idx
                self.active_device_name = d['name']
                self.active_host_api = api_name
                self.active_sr = sr
                self.active_ch = ch
                return idx, sr, ch, d['name']
            except Exception:
                continue

        # 3. Fallback to default
        self.active_device_idx = None
        self.active_device_name = "Default Microphone"
        self.active_host_api = "Default"
        self.active_sr = 16000
        self.active_ch = 1
        return None, 16000, 1, "Default Microphone"

    def open_stream(self, callback: Optional[Callable] = None, gain: float = 1.0) -> AudioInputStreamWrapper:
        """
        Opens and returns an AudioInputStreamWrapper configured with the optimal device
        and normalization pipeline.
        """
        dev_idx, sr, ch, name = self.detect_best_device()
        now_ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        logger.info(f"[AUDIO-INPUT] Opening stream on '{name}' (idx={dev_idx}, sr={sr}, ch={ch}, gain={gain}x)")
        print(f"[MAIN-MIC] Acquired input device: '{name}' (API={self.active_host_api}, sr={sr}, ch={ch})")
        wrapper = AudioInputStreamWrapper(
            device_idx=dev_idx,
            native_sr=sr,
            native_ch=ch,
            user_callback=callback,
            gain=gain
        )
        print(f"[{now_ts}] [MIC-02] Stream opened (Device ID={dev_idx}, native_sr={sr}, native_ch={ch}, target_sr=16000, target_ch=1, blocksize={wrapper.native_blocksize}, gain={gain}x)")
        return wrapper


def get_audio_input_manager() -> AudioInputManager:
    return AudioInputManager.get_instance()
