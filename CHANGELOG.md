# Changelog

All notable changes to Atom Server. The version has one source, `src/atom_server/__init__.py`, and a release is a tag `v<version>`.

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
