# SG-CUBE 2.5 — Real Windows Stability & Acceptance Test Guide

> **Status:** NOT YET RUN on target Windows hardware. Automated unit/mock tests do not replace real hardware validation.

Recommended baseline laptop:
- Windows 10/11 (64-bit, Build >= 19041)
- Intel Core i5 CPU, 16 GB RAM, Intel Iris Xe graphics, NVMe SSD
- Integrated webcam and microphone (+ Bluetooth headset for switching tests)

| # | Test Scenario | Procedure | Expected Result | Metrics to Capture | Actual Result |
| --- | --- | --- | --- | --- | --- |
| 1 | Fresh application startup | Launch `run_sgcube_web.py` cleanly | WebView2 opens, bridge binds loopback, no duplicate threads | Startup time, RSS MB, thread count | NOT RUN |
| 2 | Microphone recognition | Speak 10 normal commands at normal distance | Speech onset & end detected reliably; no clipped audio | `mic_callback_duration_ms < 20ms`, `overflow_count == 0` | NOT RUN |
| 3 | Continuous conversations | Hold a 5-turn natural conversation | Smooth turn-taking, no dropped turns | Time to first response, queue depth | NOT RUN |
| 4 | Interruption (barge-in) | Say "stop" while SG-CUBE is speaking | Playback stops immediately; stale chunks dropped | Stop latency | NOT RUN |
| 5 | Long conversations | 20+ consecutive turns | No memory growth, no stalled transcript finalization | RSS delta, thread count stability | NOT RUN |
| 6 | Camera + mic simultaneously | Run live webcam + continuous voice chat | No frame stutter or audio dropouts | Capture FPS, perception FPS, callback ms | NOT RUN |
| 7 | Camera monitoring toggle | Enable and disable camera monitoring | Monitoring pauses/resumes cleanly without lingering threads | Thread count before/after | NOT RUN |
| 8 | Network disconnect & restore | Disable Wi-Fi, speak local command, re-enable Wi-Fi | Enters offline mode, runs local command, reconnects Gemini cleanly | Recovery time, `ai_recovery_count` | NOT RUN |
| 9 | API-key failover | Trigger invalid/quota key in slot 1 with valid slot 2 | Fails over cleanly to slot 2 without crashing | Failover time | NOT RUN |
| 10 | Bluetooth headset switching | Connect/disconnect BT headset mid-session | Audio output rebinds cleanly; speech resumes | `switches_detected`, `recoveries_executed` | NOT RUN |
| 11 | Microphone device switching | Switch Windows default input device | Stream recovers cleanly without duplicate mic owners | Overflow count, recovery result | NOT RUN |
| 12 | Sleep / wake cycle | Say sleep, wait 30s, wake via wake word / UI | Camera & AI stop cleanly on sleep and restore on wake | Thread count before/after | NOT RUN |
| 13 | Application restart | Close and relaunch | Vault, memories, and settings persist; no orphan processes | Port 8000 clean, PID check | NOT RUN |
| 14 | 30-minute continuous run | Keep camera + voice running 30 minutes | Stable CPU/RAM/threads, responsive commands | CPU %, RSS MB trend | NOT RUN |
| 15 | 60-minute stability test | Keep assistant running 60 minutes with periodic use | No crashes, no leaks, healthy subsystems | Start vs end RSS/threads/errors | NOT RUN |
