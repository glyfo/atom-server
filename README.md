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
| 0.5.x and 0.6.x | 1 | the version of `atom` that lists `api_version: 1` as its minimum; a client falls back to the old synchronous endpoints on a server that has no jobs API (0.4.x) |

## Develop

```bash
python -m unittest discover -s tests -t . -p "test_*.py"     # no GPU needed: the tests use fake runtimes
python -m atom_server --workspace /tmp/atom version          # run from a checkout with PYTHONPATH=src
pip install -e .                                             # optional: the `atom-server` command
```

A release is a tag `v<version>`, and the version has one source, `src/atom_server/__init__.py`. The workflow checks that the tag is that version, runs the suite, builds `atom-server-<tag>.zip` (the package, the HyperFrames runtime files and the contract) and its `.sha256`, and publishes both.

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
