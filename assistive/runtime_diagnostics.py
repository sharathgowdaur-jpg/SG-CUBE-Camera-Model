"""
SG CUBE — Lightweight Runtime Performance & Subsystem Health Diagnostics

Tracks operational metrics without logging private audio, transcripts, camera
images, tokens, or passwords. Distinguishes HEALTHY, DEGRADED, and FAILED
components based on measured values rather than thread existence alone.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, Optional

try:
    import psutil
    _PSUTIL_AVAILABLE = True
except Exception:
    psutil = None
    _PSUTIL_AVAILABLE = False


class RuntimeDiagnostics:
    """Thread-safe lightweight metrics collector for SG CUBE."""

    def __init__(self):
        self._lock = threading.RLock()
        self._counters: Dict[str, int] = {
            "ws_reconnect_count": 0,
            "mic_overflow_count": 0,
            "mic_dropped_frames": 0,
            "camera_reconnect_count": 0,
            "ai_recovery_count": 0,
            "offline_dropped_utterances": 0,
        }
        self._gauges: Dict[str, float] = {
            "mic_callback_duration_ms": 0.0,
            "audio_queue_depth": 0.0,
            "audio_frame_age_ms": 0.0,
            "playback_queue_depth": 0.0,
            "speech_detection_latency_ms": 0.0,
            "gemini_connect_latency_ms": 0.0,
            "time_to_first_response_ms": 0.0,
            "camera_capture_fps": 0.0,
            "perception_fps": 0.0,
            "inference_duration_ms": 0.0,
            "camera_frame_age_ms": 0.0,
        }
        self._last_errors: Dict[str, str] = {}
        self._started_at = time.time()

    def increment(self, name: str, delta: int = 1) -> None:
        with self._lock:
            self._counters[name] = self._counters.get(name, 0) + int(delta)

    def set_gauge(self, name: str, value: float) -> None:
        with self._lock:
            self._gauges[name] = float(value)

    def record_error(self, subsystem: str, error_category: str) -> None:
        with self._lock:
            self._last_errors[subsystem] = str(error_category)[:64]

    def clear_error(self, subsystem: str) -> None:
        with self._lock:
            self._last_errors.pop(subsystem, None)

    def _classify_audio(self, counters: Dict[str, int], gauges: Dict[str, float]) -> str:
        if "audio" in self._last_errors:
            return "FAILED"
        if gauges.get("mic_callback_duration_ms", 0.0) > 40.0 or counters.get("mic_overflow_count", 0) > 10:
            return "DEGRADED"
        if gauges.get("audio_frame_age_ms", 0.0) > 500.0:
            return "DEGRADED"
        return "HEALTHY"

    def _classify_camera(self, gauges: Dict[str, float]) -> str:
        if "camera" in self._last_errors:
            return "FAILED"
        if gauges.get("camera_frame_age_ms", 0.0) > 2000.0:
            return "DEGRADED"
        return "HEALTHY"

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            counters = dict(self._counters)
            gauges = {k: round(v, 3) for k, v in self._gauges.items()}
            errors = dict(self._last_errors)
            audio_status = self._classify_audio(counters, gauges)
            camera_status = self._classify_camera(gauges)

        cpu_percent: Optional[float] = None
        rss_mb: Optional[float] = None
        if _PSUTIL_AVAILABLE:
            try:
                proc = psutil.Process()
                cpu_percent = round(float(proc.cpu_percent(interval=None)), 1)
                rss_mb = round(proc.memory_info().rss / (1024.0 * 1024.0), 1)
            except Exception:
                pass

        subsystems = {
            "audio": audio_status,
            "camera": camera_status,
            "ai": "FAILED" if "ai" in errors else "HEALTHY",
            "bridge": "FAILED" if "bridge" in errors else "HEALTHY",
        }
        overall = "FAILED" if "FAILED" in subsystems.values() else (
            "DEGRADED" if "DEGRADED" in subsystems.values() else "HEALTHY"
        )

        return {
            "timestamp": time.time(),
            "uptime_s": round(time.time() - self._started_at, 1),
            "overall": overall,
            "subsystems": subsystems,
            "process": {
                "cpu_percent": cpu_percent,
                "rss_mb": rss_mb,
                "thread_count": threading.active_count(),
            },
            "counters": counters,
            "gauges": gauges,
            "last_errors": errors,
        }


_GLOBAL_DIAGNOSTICS: Optional[RuntimeDiagnostics] = None
_GLOBAL_DIAG_LOCK = threading.Lock()


def get_runtime_diagnostics() -> RuntimeDiagnostics:
    global _GLOBAL_DIAGNOSTICS
    with _GLOBAL_DIAG_LOCK:
        if _GLOBAL_DIAGNOSTICS is None:
            _GLOBAL_DIAGNOSTICS = RuntimeDiagnostics()
        return _GLOBAL_DIAGNOSTICS
