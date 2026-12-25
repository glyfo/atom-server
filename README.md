# Atom Server

The GPU node of [Atom](https://github.com/glyfo/atom): a Windows service that runs AI models and renders video on an NVIDIA GPU, behind one authenticated HTTP API.

## What it offers

```
              Atom client (Mac)
                     |
              HTTP API  :9077
                     |
     +-----------+---+-------+-------------+
     |           |           |             |
    Text      Images    Video render    Status
     |           |           |
 llama.cpp   stable-     HyperFrames
 (3 models)  diffusion   + Chromium
             .cpp        + FFmpeg
```

| Capability | Use it to | Call | Model |
| --- | --- | --- | --- |
| Text and code | answer, summarize, write code | `POST /v1/chat/completions` | `lfm3-1.7b` |
| Decisions | choose an option, with probabilities | `POST /decide` | `d1-3b` |
| Extraction | pull structured data out of a document | `POST /extract` | `nuextract-2.0-2b` |
| Images | draw a picture from a prompt | `POST /v1/images/generations` | `z-image-turbo-q4` |
| Video render | turn a HyperFrames project into an MP4 | `POST /jobs` (`kind: render`) | HyperFrames, on the GPU or the CPU |
| Status | know if the node is up and ready | `GET /health`, `GET /ready`, `GET /status` | |

Every call except pairing needs the token that `atom pair` issues.

> **Note:** video generation with the Wan models (`/video`) is experimental and is not validated for production.

## Premium-video render foundation

Atom keeps the verified HyperFrames Producer, engine and CLI pin at `0.10.15` for this release. Before a provider becomes ready, Atom verifies that all three installed packages match that pin; `/status.services.hyperframes` and `GET /skills` then expose the runtime report that was actually started. A later HyperFrames version change is deliberately a separate RTX canary, not part of the effects foundation.

The renderer remains one Atom-managed service: it listens only on loopback with a per-process bearer token, serializes renders, bounds worker requests in Atom, restricts render-page networking, and confirms hardware WebGL before it exposes `remote.gpu`. For production compositions, request `provider: "remote.gpu"` with `capture: "screenshot"`; this is the verified route for the current NVIDIA node. This update prepares the runtime for a future local effects library; it does not add effects or change existing productions.

## Keeping the node awake

While it runs, the server asks Windows not to suspend the node (`/status` shows `power.keep_awake`). It does not stop a suspend that a person asks for with the lid or the power button; for a laptop that must serve with the lid closed, set the power plan: `powercfg /change standby-timeout-ac 0` and the lid action to "Do nothing".

## How long work runs

Images and renders take minutes, so they run as **jobs**: `POST /jobs` answers at once with an id, `GET /jobs/<id>` says the state and progress, `GET /jobs/<id>/result` downloads the file, and `DELETE /jobs/<id>` cancels it.

- A retry with the same idempotency key is the same job, and a download resumes where it stopped and is checked with a SHA-256.
- The GPU is held with a lease that frees itself, and a watchdog cancels a job that stalls.
- Every log line has a timestamp and a request id.

See [`docs/atom-server-jobs-api.md`](docs/atom-server-jobs-api.md). The contract that clients rely on is [`contract/atom-server-api.v1.json`](contract/atom-server-api.v1.json); this repository owns it and tests the server against it.

## Standards

The routes follow the interfaces that other servers of this kind already offer, so existing clients work: the chat API of OpenAI (`/v1/chat/completions`, `/v1/models`), its image API (`/v1/images/generations`: one image per request, as base64) and the health routes of the Open Inference Protocol (`/v2/health/live`, `/v2/health/ready`). Jobs, rendering and the Atom-specific routes have no market standard and are described in the [contract](contract/atom-server-api.v1.json), which is also published as an [OpenAPI 3.1 document](contract/openapi.json).

## Install (Windows, no elevation)

> **Platform:** Atom Server supports **Windows only** for now (an NVIDIA GPU is needed for image generation and GPU rendering). Linux and macOS nodes are not covered.

One command, in PowerShell on the Windows node:

```powershell
irm https://raw.githubusercontent.com/glyfo/atom-server/main/install.ps1 | iex
```

It installs the latest release and starts the server, which prints the IP of the node and a one-time pairing code. On the Mac: `atom connect --host <ip> --pair-code <code>`. To install a given release, or not to start the server: save the script and run it with `-Version v0.5.0` or `-NoStart`.

The installer downloads one release asset, `atom-server-<version>.zip`, and refuses it when it does not match the published `.sha256`. It keeps the node's identity, host and port when it updates an existing install, and it needs Python 3.10 or later.

The installer installs the exact `package-lock.json` and does not edit files inside `node_modules`. Windows' per-executable GPU preference and Atom's runtime WebGL probe remain the source of truth for GPU selection.

## Reset a Windows node

The cleanup script is a preview by default and removes nothing until `-Remove` is supplied. It only accepts workspaces it can identify as Atom Server, stops the server before deletion, removes Atom-specific GPU preferences and user `PATH` entries, and leaves Python, NVIDIA, and other browsers untouched. Atom keeps its two isolated browser runtimes under one root: `browsers\playwright` and `browsers\hyperframes`. The optional switch removes the legacy external HyperFrames cache used by releases before 0.6.18.

For a complete reset in one PowerShell command:

```powershell
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/glyfo/atom-server/main/scripts/clean-atom-install.ps1))) -Remove -IncludeLegacyHyperFramesCache -Confirm:$false
```

```powershell
irm https://raw.githubusercontent.com/glyfo/atom-server/main/scripts/clean-atom-install.ps1 -OutFile .\clean-atom-install.ps1
.\clean-atom-install.ps1
.\clean-atom-install.ps1 -Remove -IncludeLegacyHyperFramesCache
```

Restart Windows after cleanup, then use the installer above for a fresh node.

## Check a Mac (Apple Silicon)

Atom Server does not support macOS as a production node yet. To check whether an Apple Silicon Mac has the hardware and the local software needed for a future node, copy and paste this command in Terminal:

```bash
curl -fsSL https://raw.githubusercontent.com/glyfo/atom-server/main/scripts/check-mac.sh | bash -s -- --quick
```

The quick check only inspects the Mac and writes a report at `~/atom-mac-check/report.txt`; it installs nothing and sends nothing. The complete image-generation test is intentionally not included in this one-line command: it downloads about 6.6 GB and should be run only after reviewing the script. To run the performance diagnostic, copy and paste:

```bash
curl -fsSL https://raw.githubusercontent.com/glyfo/atom-server/main/scripts/check-mac.sh | bash -s -- --benchmark
```

It compares the image engine's attention mode, VAE tiling, and 8- versus 12-step balanced profiles; it does not change Mac settings.

## Compatibility

| Atom Server | `api_version` | Atom client |
| --- | --- | --- |
| 0.5.x, 0.6.x | 1 | the version of `atom` that lists `api_version: 1` as its minimum; a client falls back to the old synchronous endpoints on a server that has no jobs API (0.4.x) |

## Layout

```
src/atom_server/
  config.py       constants, configuration, credentials, pairing, state, logging
  processes.py    process identity: is this PID the process that Atom started
  jobs.py         the job table: idempotency, progress, cancel, sweep, ranged results
  gpu.py          GPU admission with leases, and GPU sampling
  graphics.py     Chromium/WebGL graphics capability
  motion.py       the motion timeline Skills that the server still serves
  system.py       hardware, the llama.cpp and image runtimes, their probes
  hyperframes.py  the HyperFrames render service manager
  deployment.py   download, verify and start the models and runtimes
  status.py       what the node is: capabilities, readiness, connection addresses
  api.py          the HTTP server, the handler and the job runners
  cli.py          start, stop, pair, revoke, status, version
  atom.json       the registry of models and runtimes (package data)
tests/  contract/  docs/  hyperframes/  install.ps1  pyproject.toml
```

A module imports only the ones above it in this list order (`tests/test_package.py` enforces it), and calls across modules are written `_module.function`, so a test patches the function where it is defined.

## Contributing and security

See [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md) and the [changelog](CHANGELOG.md).

## License

Apache-2.0. See `LICENSE` and `NOTICE`.
