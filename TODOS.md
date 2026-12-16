# TODOS (freefall-copilot fork)

Deferred work that would meaningfully improve this fork. Each entry says what, why, where to start and what it waits on.

## 1. Benchmark Apple-silicon speech engines against parakeet:v3

- **What:** compare the on-device `parakeet:v3` (ONNX Runtime, CPU) with Apple SpeechAnalyzer/SpeechTranscriber (macOS 26+), FluidAudio (CoreML, Neural Engine), WhisperKit, parakeet-mlx / mlx-whisper (Metal) and whisper.cpp built with Metal and a CoreML encoder.
- **Why:** on-device speech-to-text is the only voice path this fork shows, and it runs on the CPU. The Neural Engine or Metal may cut the time from the end of speech to final text, which every voice request waits on.
- **Context:** upstream PR #851 adds an offline speech comparison harness (matched WAVs, critical-phrase scoring). Gate on critical-phrase accuracy (negations, ordinals, app names) no worse than `parakeet:v3`; rank on end of speech → final text p50/p95, time to first partial and cold start; record RAM and download size. An engine that runs in the Swift app needs a new client → brain `voice.transcript` protocol message, accepted only from the authenticated app connection, that feeds the same addressed-to-agent and steering path as brain speech-to-text. Keep `parakeet:v3` as the fallback for Intel, older macOS and the Windows and Linux clients.
- **Depends on:** #851 (or our own copy of its harness).

## 2. Developer ID signing and notarization

- **What:** sign and notarize the macOS DMG with an Apple Developer ID.
- **Why:** releases are ad-hoc signed today, so every user has to click "Open Anyway" once and Gatekeeper warns them first.
- **Context:** `.github/workflows/release.yml` already signs and notarizes when its signing and notary secrets are present; with none set it builds an ad-hoc signed DMG. Needs an Apple Developer Program membership ($99 a year).
- **Depends on:** someone owning the Apple developer account and the secrets.

## 3. Signed self-update feed

- **What:** add a release-signing key to `src/freefall/update_keys.json` and sign each release manifest.
- **Why:** fork users get no update prompts, so old builds keep running with old SDK and security fixes.
- **Context:** `src/freefall/update.py` `FEED_REPO` already points at this fork. Upstream ships with an empty key list, which keeps self-update off; the same is true here until a key exists. Decide where the private key lives (an Actions secret) and who can rotate it.
- **Depends on:** the release pipeline producing the fork's builds; a key-custody decision.

## 4. Native Copilot realtime audio for Live mode

- **What:** when the GitHub Copilot SDK ships realtime or audio-input sessions, add a native Live backend to replace the cascaded `copilot-live:` backend (local speech detection and speech-to-text, then one Copilot text turn per utterance, then local speech).
- **Why:** lower latency from the end of speech to the first action, and real barge-in.
- **Context:** in SDK 2.0.14 audio exists only as an experimental tool-result content type, and model capabilities report `vision` but nothing for audio. Re-check on every SDK version bump. Implement it against `live/base.py` `LiveBackend`, like `live/gemini.py`.
- **Depends on:** a GitHub Copilot SDK release with realtime audio.

## 5. Copilot on the Windows and Linux clients

- **What:** test and document the `copilot:` planner on the Windows and Linux clients.
- **Why:** the brain is cross-platform, but the Copilot path (trusted `copilot` binary search, sign-in credentials, the private Copilot home and its lock) is tested on macOS only.
- **Context:** `make test-windows` and `make test-linux`; the binary search order and credential stores differ by OS; the app-side sign-in UI is macOS only.
- **Depends on:** the `copilot:` provider and its tests landing.
