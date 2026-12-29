# Changelog

All notable changes to Atom Server. The version has one source, `src/atom_server/__init__.py`, and a release is a tag `v<version>`.

## 0.6.31

- The installer shows one pairing code, the final one. It used to show an earlier code that no longer worked.
- The background server no longer writes the pairing code to `logs/atom.log`.

## 0.6.30

- Pins `av==17.1.0` in the voice runtime. An unpinned `av` 19 broke `faster-whisper` 1.2.1, so `voice.synthesis` failed while voice reported ready. Existing installs repair themselves when updated.

## 0.6.29

- Fixes premium effect plans for single `image` and `cta` scenes, which applied the same effect twice and could not be assembled.
- Fixes `whip-pan` and `cinematic-zoom` used as exit transitions: their starting state (blur, offset or reduced opacity) no longer covers the whole scene.
- Keeps local validation evidence out of the release archive.

## 0.6.28

- Accept the CPU wheel's actual PyTorch version (`2.2.2+cpu`) so Kokoro and Whisper bootstrap can complete on Windows.

## 0.6.27

- Adds the authenticated `music.generate` remote Skill. The Windows node creates deterministic, original procedural soundtrack WAVs with FFmpeg and returns a SHA-256 attestation plus loudness and peak measurements.
- Adds authenticated, streamed binary artifact upload/download/delete with SHA-256 validation and a 24-hour expiry. Media artifacts are bounded at 256 MiB each, so MP4s do not need to be wrapped in JSON/base64 for later remote Skills.
- Adds `audio.mix` on the Windows CPU. The remote Skill takes three uploaded media artifact ids, validates and mixes them with FFmpeg, then returns a checked MP4 artifact id for streamed download.
- Provisions pinned Kokoro-82M and faster-whisper-small in a versioned, isolated Windows CPU runtime. Factory voice synthesis and speech transcription now run on the server, return authenticated media artifacts or timed SRT, and have no client-side model fallback.
- Reports voice and transcription readiness only after every pinned package and model file has been installed and integrity-checked; rechecks model hashes if files change after installation.
- Advertises remote music generation in `/skills` and `/capabilities`, with readiness tied to the node's FFmpeg installation.

## 0.6.26

- Skips video model provisioning by default.

## 0.6.25

- Hardens the premium HyperFrames workflow: project-wide effect selection that honors per-video caps, stricter plan validation in the assembler, and starter examples.

## 0.6.24

- Issues a fresh four-digit pairing code after full runtime/model preparation, so the code printed for connection does not expire while the installer waits for first-run downloads.

## 0.6.23

- Makes a clean install wait for the complete configured runtime/model bootstrap, then verifies NVIDIA WebGL directly with the exact HyperFrames Chromium executable. This removes the invalid installer check against local CLI status, which has no remote service section.
- Recovers deployment records whose owning Atom/bootstrap process is no longer alive, so interrupted downloads no longer block all later provisioning as “Another deployment is active.”
- Uses a four-digit numeric, single-use pairing code with five failed-attempts maximum and the existing ten-minute expiry.

## 0.6.22

- Prints the resolved Atom Server version as soon as installation begins, before downloading or starting services.
- Waits for the live HyperFrames `remote.gpu` provider to finish startup verification before deciding installation success. A transient initial status no longer aborts installation while the NVIDIA probe is still starting; a final failure includes the last observed provider reason.

## 0.6.21

- Validates the HyperFrames GPU provider with the exact `PRODUCER_HEADLESS_SHELL_PATH` executable and the same ANGLE/D3D11 WebGL probe confirmed on the RTX 5060 node. Startup reports the detected renderer or a concrete probe failure instead of relying on HyperFrames' separate GPU probe path.
- Keeps the installer success gate tied to a live `remote.gpu` provider reporting an NVIDIA renderer.
- Includes a versioned, read-only Windows GPU validator that compares the HyperFrames and Playwright Chromium renderers.

## 0.6.20

- Removes the invalid Windows reset documentation and its cleanup script. A reset must be performed through a verified installer workflow, not an unverified deletion helper.
- Updates the pinned FFmpeg archive after the previous upstream build was removed, retaining a verified SHA-256 check before extraction.
- Keeps Atom Server running when the HyperFrames GPU probe fails, so diagnostics remain reachable while `remote.gpu` stays explicitly blocked.
- Restores the verified HyperFrames `0.10.15` runtime after `0.10.72` stalled before its RTX WebGL probe on the Windows node. The upgrade remains blocked until it has its own successful RTX canary.

## 0.6.19

- Pins the complete HyperFrames runtime to `0.10.72`, the latest compatible upstream release. Atom continues to enforce matching Producer, Engine, and CLI versions before exposing a provider; remaining audit findings are inherited from upstream `linkedom`/`htmlparser2` dependencies without a compatible remediation.
- Retains the proven Windows disk capture route pending a real RTX canary of the newer upstream streaming lifecycle.

## 0.6.18

- Consolidates Atom-managed Chromium storage under `AppData\\Local\\Atom\\browsers`: `playwright` for Atom graphics and `hyperframes` for premium GPU rendering. The runtimes remain version-isolated while their GPU assignments and cleanup live under one visible Atom root.
- Adds `scripts/clean-atom-install.ps1`, a preview-first, ownership-checked cleanup utility. It stops Atom safely, removes only Atom-specific files, GPU preferences, and `PATH` entries, and can explicitly remove the legacy external HyperFrames cache.

## 0.6.17

- Adds the premium HyperFrames effects library to release artifacts, including multi-composition assembly, runtime bootstrap, project-level validation, and end-to-end contracts for effect bindings, CSS, manifests, and render roots.
- The Windows installer now prints its successful-installation message only after the live HyperFrames probe verifies the NVIDIA renderer. A `-NoStart` invocation explicitly reports a staged installation instead.
- Fixes the CI import formatting check so the release gate completes consistently.

## 0.6.15

- The installer now obtains the exact Chromium executable from `hyperframes browser path`, verifies Windows persisted its RTX preference, performs a clean Atom start, and refuses to report installation success unless the live HyperFrames GPU probe confirms NVIDIA. An old cached browser can no longer silently become the launcher path after an update.

## 0.6.14

- Windows HyperFrames renders now use the Producer's disk capture route. The pinned Producer 0.10.15 streaming encoder could throw `ReadableStream is already closed` after a successful GPU result was delivered, terminating the long-lived GPU service and making the next render fail. The renderer still uses NVIDIA Chromium hardware WebGL and NVENC H.264 encoding; only the temporary frame transport changes.

## 0.6.7

- Atom now treats the verified `0.10.15` HyperFrames Producer, engine and CLI as one exact runtime: it verifies all three installed package versions against `atom.json` before exposing a render provider, and records the Node, package, browser and security-policy evidence for each running provider in `/status.services.hyperframes` and `GET /skills`. A HyperFrames upgrade remains a separate RTX canary.
- A first `remote.gpu` render now starts and verifies its provider itself instead of requiring an earlier status probe to create the GPU report.
- The Windows installer no longer patches HyperFrames' private `node_modules` source. It keeps the upstream lockfile byte-for-byte, applies Windows' per-executable high-performance GPU preference, and lets Atom's hardware WebGL probe verify the real renderer.

## 0.6.6

- A render may ask for more than one worker and for another way of capturing: `workers` (1 up to the processors of the node, at most 8) and `capture` (`screenshot`, the way that works on this node, or `fast`, which leaves the choice to the Producer and failed at frame 0 on this GPU node with HyperFrames 0.10.15). The server sent `workers: 1` always, and a render of 1,050 frames took about 100 s with one browser page capturing at about 10 frames a second while the GPU was almost idle (51 to 56 C, 18 W). The `execution` of a render says the `workers`, the `capture` and the `cpu_count` that it used, and `/system` says `cpu_count`. Nothing changes for a client that does not ask.

## 0.6.5

- The GPU is measured for why it is slow, not only for how busy it is. The samples that the server takes while a picture or a render is made now carry the temperature, the power, the clock of the cores and the reasons for which the GPU lowers its clock (power cap, thermal slowdown), and the summary of a job (`result.execution.gpu`) says the peak temperature, the lowest and the mean clock, the peak power and the slowdowns seen. A laptop GPU took 204 s for a picture that took 155 s the hour before, and nothing said why. `/status` has a `gpu` block with the same fields for now.
- A job says how long it waited and how long the node worked: `queue_seconds` and `run_seconds` (before, a client that asked several pictures at once could not tell the wait from the work).
- `GET /jobs?limit=N` lists the jobs that the table still holds, newest first, with those times and the `execution` of each.

## 0.6.4

- An image request that finds the image runtime (stable-diffusion.cpp) down starts it from what is installed, once (a lock makes the other requests wait for it), and goes on. Before, the runtime was started only by `atom start` on the Windows host: after a suspension or a crash every image failed with `image_runtime_unavailable` until a person went to the node, and `/status` kept `image`, `video`, `text_to_video` and `image_to_video` as `blocked`. If it cannot be started the answer says why.

## 0.6.3

- The server asks Windows not to suspend the node while it runs (`SetThreadExecutionState` with `ES_SYSTEM_REQUIRED`, from the thread that serves). The node is a laptop, and after its idle time it suspended: the Mac lost the server in the middle of a production three times in two days ("Host is down", then "Connection refused"). `/status` reports it in `power` (`keep_awake` and the reason). The display may still go off, and a suspend that a person asks for with the lid or the power button is not stopped: that needs the power plan of the machine (`powercfg /change standby-timeout-ac 0`).

## 0.6.2

- A text runtime that an image released to free GPU memory is reported as `idle` ("the first request starts it") and no longer as `blocked`, in `/status` and `atom status`. `/ready` counts an idle capability as usable and lists it in `capabilities_idle`. A client that checked for `ready` before a test no longer aborts right after an image was made.
- The installer reads the `.sha256` of the release from a file (GitHub serves it as octet-stream, so its content was bytes).

## 0.6.1

- Standard routes: `POST /v1/images/generations` (the image API of OpenAI) and `GET /v2/health/live` and `/v2/health/ready` (Open Inference Protocol).
- `contract/openapi.json`, generated from the contract.
- Linting (ruff), type checking (mypy) and a coverage floor in CI; security, contributing and issue templates; Dependabot.

## 0.6.0

- The server is one installable Python package, `src/atom_server`, split by responsibility, and runs as `python -m atom_server`.
- The installer copies the whole package, removes the loose files of older versions, and installs the latest release with one command.

## 0.5.0

- First release of this repository: jobs API (`/jobs`) with idempotency keys, ranged and checksummed downloads, GPU leases, a watchdog, request ids, `/ready`, and a checksum-verified installer.
