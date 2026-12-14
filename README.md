# Atom Server

The GPU node of [Atom](https://github.com/glyfo/atom): a Windows service that generates images, text, decisions and extractions, and renders HyperFrames video, behind one authenticated HTTP API.

Long work runs as **jobs** (`POST /jobs`, `GET /jobs/<id>`, `GET /jobs/<id>/result`, `DELETE /jobs/<id>`) with idempotency keys, ranged downloads checked with a SHA-256, GPU leases that free themselves, a watchdog, request ids in every log line, and `/health` and `/ready`. See [`docs/atom-server-jobs-api.md`](docs/atom-server-jobs-api.md). The contract that clients rely on is [`contract/atom-server-api.v1.json`](contract/atom-server-api.v1.json); this repository owns it and tests the server against it.

## What it offers

```mermaid
flowchart LR
    C["Atom client<br/>(Mac CLI)"] -->|"HTTPS + token"| API

    subgraph NODE["Atom Server node (Windows + NVIDIA GPU)"]
        API["HTTP API<br/>:9077"]
        API --> TXT["Text and decisions<br/>/v1/chat/completions · /run · /decide · /extract"]
        API --> IMG["Images<br/>/image · job kind: image"]
        API --> RND["Video render<br/>job kind: render · /skills/run"]
        API --> VID["Video generation (experimental)<br/>/video"]
        API --> JOBS["Jobs: submit, poll, cancel, download<br/>/jobs · /jobs/{id} · /jobs/{id}/result"]
        API --> OPS["Operations<br/>/health · /ready · /status · /capabilities · /models · /logs"]

        TXT --> LLM["llama.cpp<br/>lfm3-1.7b (text, code)<br/>d1-3b (decisions)<br/>nuextract-2.0-2b (extraction)"]
        IMG --> SD["stable-diffusion.cpp<br/>z-image-turbo-q4"]
        VID --> WAN["stable-diffusion.cpp<br/>wan21-t2v-1.3b-q4<br/>wan21-vace-1.3b-q4km"]
        RND --> HF["HyperFrames + Chromium + FFmpeg<br/>(GPU or CPU)"]
        JOBS --> IMG
        JOBS --> RND
        GPU["GPU lease: one heavy job at a time,<br/>images before background work"] -.- IMG
        GPU -.- RND
    end
```

| You want | Call | Served by |
| --- | --- | --- |
| Chat, code, a short answer | `POST /v1/chat/completions` (OpenAI-compatible), `POST /run` | `lfm3-1.7b` on llama.cpp |
| A decision with probabilities | `POST /decide` | `d1-3b` |
| Structured data out of a document | `POST /extract` | `nuextract-2.0-2b` |
| A picture | `POST /jobs` with `kind: image` (or `POST /image`) | `z-image-turbo-q4` |
| A rendered video | `POST /jobs` with `kind: render` | HyperFrames on the GPU or the CPU |
| Whether the node is up and ready | `GET /health`, `GET /ready`, `GET /status` | the server itself |

Every call except pairing needs the token that `atom pair` issues. Long work (images, renders) runs as a **job**: the call answers at once with an id, and the client polls and downloads the result (see [`docs/atom-server-jobs-api.md`](docs/atom-server-jobs-api.md)). Video generation with the Wan models is experimental and is not validated for production.

## Install (Windows, no elevation)

> **Platform:** Atom Server supports **Windows only** for now (an NVIDIA GPU is needed for image generation and GPU rendering). Linux and macOS nodes are not covered.

One command, in PowerShell on the Windows node:

```powershell
irm https://raw.githubusercontent.com/glyfo/atom-server/main/install.ps1 | iex
```

It installs the latest release and starts the server, which prints the IP of the node and a one-time pairing code. On the Mac: `atom connect --host <ip> --pair-code <code>`. To install a given release, or not to start the server: save the script and run it with `-Version v0.5.0` or `-NoStart`.

The installer downloads one release asset, `atom-server-<version>.zip`, and refuses it when it does not match the published `.sha256`. It keeps the node's identity, host and port when it updates an existing install, and it needs Python 3.10 or later.

## Compatibility

| Atom Server | `api_version` | Atom client |
| --- | --- | --- |
| 0.5.x and 0.6.x | 1 | the version of `atom` that lists `api_version: 1` as its minimum; a client falls back to the old synchronous endpoints on a server that has no jobs API (0.4.x) |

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

## License

Apache-2.0. See `LICENSE` and `NOTICE`.
