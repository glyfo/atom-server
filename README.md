# Atom Server

The GPU node of [Atom](https://github.com/glyfo/atom): a Windows service that generates images, text, decisions and extractions, and renders HyperFrames video, behind one authenticated HTTP API.

Long work runs as **jobs** (`POST /jobs`, `GET /jobs/<id>`, `GET /jobs/<id>/result`, `DELETE /jobs/<id>`) with idempotency keys, ranged downloads checked with a SHA-256, GPU leases that free themselves, a watchdog, request ids in every log line, and `/health` and `/ready`. See [`docs/atom-server-jobs-api.md`](docs/atom-server-jobs-api.md). The contract that clients rely on is [`contract/atom-server-api.v1.json`](contract/atom-server-api.v1.json); this repository owns it and tests the server against it.

## Install (Windows, no elevation)

One command, in PowerShell on the Windows node:

```powershell
irm https://raw.githubusercontent.com/glyfo/atom-server/main/install.ps1 | iex
```

It installs the latest release and starts the server, which prints the IP of the node and a one-time pairing code. On the Mac: `atom connect --host <ip> --pair-code <code>`. To install a given release, or not to start the server: save the script and run it with `-Version v0.5.0` or `-NoStart`.

The installer downloads one release asset, `atom-server-<version>.zip`, and refuses it when it does not match the published `.sha256`. It keeps the node's identity, host and port when it updates an existing install, and it needs Python 3.10 or later.

## Compatibility

| Atom Server | `api_version` | Atom client |
| --- | --- | --- |
| 0.5.x | 1 | the version of `atom` that lists `api_version: 1` as its minimum; a client falls back to the old synchronous endpoints on a server that has no jobs API (0.4.x) |

## Develop

```bash
python -m unittest tests.test_atom tests.test_server_jobs tests.test_server_hyperframes tests.test_contract
```

No GPU is needed: the tests use fake runtimes. A release is a tag `v<SERVER_VERSION>`; the workflow runs the suite, builds the zip and its checksum, and publishes both.

## Files

| File | What it is |
| --- | --- |
| `atom.py` | The HTTP server, pairing, configuration, runtimes, jobs endpoints |
| `server_jobs.py` | The job table: idempotency, progress, cancel, sweep, ranged results |
| `server_gpu.py` | GPU admission with leases, and GPU sampling |
| `server_hyperframes.py` | The HyperFrames render service manager (log lines carry a timestamp) |
| `server_graphics.py` | Chromium/WebGL graphics capability |
| `media_motion.py` | The motion timeline Skills that the server still serves |
| `hyperframes/` | The pinned Node runtime of the render service |

## License

Apache-2.0. See `LICENSE` and `NOTICE`.
