"""
SG CUBE 2.5 — Reliability, Audio, Concurrency & Performance Regression Tests

Deterministic tests using mocks/in-memory buffers (no physical hardware required).
Real Windows hardware acceptance tests are documented in docs/WINDOWS_STABILITY_ACCEPTANCE.md.
"""

import queue
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
from starlette.testclient import TestClient

from assistive.audio_arbiter import (
    AudioArbiter,
    PRIORITY_MEDIA,
    PRIORITY_SAFETY,
    PRIORITY_SPEECH,
)
from assistive.audio_input_manager import (
    SUPPORTED_SAMPLE_RATES,
    TARGET_FRAME_BYTES,
    TARGET_FRAME_SAMPLES,
    TARGET_SAMPLE_RATE,
    StreamingResampler,
)
from assistive.offline_voice import OfflineVoiceLoop
from assistive.runtime_diagnostics import RuntimeDiagnostics
from bridge_server import BridgeServer

ORIGIN = "http://127.0.0.1:8000"
BASE_URL = "http://127.0.0.1:8000"


# =========================================================================
# 1. Audio Stream Contract & Continuous Stateful Resampling
# =========================================================================

@pytest.mark.parametrize("native_sr", SUPPORTED_SAMPLE_RATES)
def test_streaming_resampler_emits_exact_1024_sample_frames(native_sr):
    resampler = StreamingResampler(native_sr=native_sr, target_sr=TARGET_SAMPLE_RATE)
    # Generate 1 second of a 440 Hz sine wave in ~64ms callback chunks
    total_samples = native_sr
    t = np.arange(total_samples, dtype=np.float32) / float(native_sr)
    signal = (np.sin(2.0 * np.pi * 440.0 * t) * 12000.0).astype(np.int16)

    chunk_size = max(256, int(round(native_sr * 0.064)))
    frames = []
    for i in range(0, total_samples, chunk_size):
        frames.extend(resampler.push(signal[i:i + chunk_size]))

    assert len(frames) >= 14  # ~15.625 frames per second @ 64ms/frame
    for f in frames:
        assert len(f) == TARGET_FRAME_BYTES
        assert len(f) // 2 == TARGET_FRAME_SAMPLES


def test_streaming_resampler_rejects_unsupported_rate():
    with pytest.raises(ValueError):
        StreamingResampler(native_sr=12345)


def test_streaming_resampler_soft_limiting_prevents_clipping_overflow():
    resampler = StreamingResampler(native_sr=16000)
    loud = np.full(TARGET_FRAME_SAMPLES, 28000, dtype=np.int16)
    frames = resampler.push(loud, gain=5.0)
    assert len(frames) == 1
    out = np.frombuffer(frames[0], dtype=np.int16)
    assert int(np.max(np.abs(out))) <= 32767
    assert int(np.max(np.abs(out))) > 25000


def test_streaming_resampler_handles_partial_native_buffers():
    resampler = StreamingResampler(native_sr=44100)
    collected = []
    for _ in range(20):
        tiny = np.full(300, 1000, dtype=np.int16)
        collected.extend(resampler.push(tiny))
    assert len(collected) >= 2
    for f in collected:
        assert len(f) == TARGET_FRAME_BYTES


# =========================================================================
# 2. AudioArbiter Condition-Variable Wakeup & Preemption Safety
# =========================================================================

def test_arbiter_preempts_lower_priority_outside_lock():
    arb = AudioArbiter()
    preempted = threading.Event()
    arb.register_preempt_callback("MEDIA_PLAYER", lambda: (
        preempted.set(),
        # Verify state lock is not deadlocked from callback thread
        arb.get_status(),
    ))

    with arb.acquire(priority=PRIORITY_MEDIA, source_tag="MEDIA_PLAYER"):
        assert arb.get_status()["current_owner"] == "MEDIA_PLAYER"
        with arb.acquire(priority=PRIORITY_SAFETY, source_tag="SAFETY_ALERT"):
            assert preempted.is_set()
            assert arb.get_status()["current_owner"] == "SAFETY_ALERT"
    assert not arb.is_speaking()


def test_arbiter_wakes_waiter_immediately_on_release():
    arb = AudioArbiter()
    release_done = threading.Event()
    acquired_t = []

    def holder():
        with arb.acquire(priority=PRIORITY_SPEECH, source_tag="HOLDER"):
            time.sleep(0.05)
        release_done.set()

    t1 = threading.Thread(target=holder)
    t1.start()
    time.sleep(0.01)
    t_start = time.monotonic()
    with arb.acquire(priority=PRIORITY_SPEECH, source_tag="WAITER"):
        acquired_t.append(time.monotonic() - t_start)
    t1.join(timeout=2.0)

    assert release_done.is_set()
    # Must wake up rapidly after holder releases (~50ms), NOT stall full 400ms
    assert acquired_t[0] < 0.25


# =========================================================================
# 3. OfflineVoiceLoop Ownership, Bounded Queue & Non-Blocking Transcription
# =========================================================================

def test_offline_voice_drops_stale_utterances_when_queue_full():
    loop = OfflineVoiceLoop(
        engine=MagicMock(),
        speak=lambda _t: None,
        is_speaking=lambda: False,
        should_run=lambda: False,
        transcriber=MagicMock(),
        speech_gate=MagicMock(),
    )
    for i in range(5):
        loop._enqueue_utterance(f"utt-{i}".encode("utf-8"))
    assert loop._tx_queue.qsize() == 2
    assert loop._dropped_utterances == 3


def test_offline_voice_100_start_stop_cycles_no_thread_leak():
    loop = OfflineVoiceLoop(
        engine=MagicMock(),
        speak=lambda _t: None,
        is_speaking=lambda: False,
        should_run=lambda: False,
        transcriber=MagicMock(),
        speech_gate=MagicMock(),
    )
    base_threads = threading.active_count()
    for _ in range(100):
        loop.start()
        loop.stop()
    # Allow brief OS cleanup
    time.sleep(0.05)
    assert not loop.running
    assert threading.active_count() <= base_threads + 1


# =========================================================================
# 4. Runtime Diagnostics & Authenticated Endpoint
# =========================================================================

def test_runtime_diagnostics_classifies_healthy_degraded_failed():
    diag = RuntimeDiagnostics()
    snap = diag.snapshot()
    assert snap["overall"] == "HEALTHY"
    assert snap["subsystems"]["audio"] == "HEALTHY"

    diag.set_gauge("mic_callback_duration_ms", 55.0)
    assert diag.snapshot()["subsystems"]["audio"] == "DEGRADED"
    assert diag.snapshot()["overall"] == "DEGRADED"

    diag.record_error("camera", "DeviceDisconnected")
    snap2 = diag.snapshot()
    assert snap2["subsystems"]["camera"] == "FAILED"
    assert snap2["overall"] == "FAILED"

    diag.clear_error("camera")
    diag.set_gauge("mic_callback_duration_ms", 2.0)
    assert diag.snapshot()["overall"] == "HEALTHY"


def test_runtime_diagnostics_endpoint_requires_bridge_auth(tmp_path):
    server = BridgeServer(dist_dir=str(tmp_path / "dist"))
    with TestClient(server.build_starlette_app(), base_url=BASE_URL) as client:
        assert client.get("/api/diagnostics/runtime", headers={"Origin": ORIGIN}).status_code == 401
        tok = client.get("/api/bridge-token", headers={"Origin": ORIGIN}).json()["token"]
        ok = client.get(
            "/api/diagnostics/runtime",
            headers={"Origin": ORIGIN, "Authorization": f"Bearer {tok}"},
        )
        assert ok.status_code == 200
        body = ok.json()
        assert body["overall"] in ("HEALTHY", "DEGRADED", "FAILED")
        assert "process" in body and "thread_count" in body["process"]
