from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from . import api as _api
from . import config as _config
from . import deployment as _deployment
from . import power as _power
from . import processes as _processes
from . import status as _status
from .hyperframes import stop_hyperframes_processes


def server_message(config: dict, workspace: Path, pairing_code: str | None = None) -> str:
    urls = _status.mac_connection_urls(config)
    if urls:
        address = urllib.parse.urlparse(urls[0]).hostname
    else:
        address = "unavailable (run ipconfig)"
    lines = [f"Windows server IP: {address}"]
    if pairing_code:
        lines.append(f"Pairing code: {pairing_code} (expires in 10 minutes)")
    else:
        lines.append("Create a code: atom pair")
    return "\n".join(lines)


def serve(workspace: Path, pairing_code: str | None = None, marker: str | None = None) -> None:
    config = _config.load_config(workspace)
    # A code handed over by `atom start` was already shown there. Printing it again would leave it in logs/atom.log.
    handed_over = pairing_code or os.environ.pop("ATOM_PAIRING_CODE", None)
    new_code = None
    if not handed_over:
        new_code, _ = _config.create_pairing(workspace)
    state = _config.load_state(workspace)
    state["server"] = {"pid": os.getpid(), "marker": marker or "atom-server-foreground", "started_at": int(time.time())}
    _config.save_state(workspace, state)
    server = _api.AtomHTTPServer((config["host"], int(config["port"])), workspace)
    print(server_message(config, workspace, new_code))
    awake = _power.keep_awake()
    if sys.platform == "win32":
        print("Keeping the node awake while the server runs" if awake else f"Could not keep the node awake: {_power.status()['reason']}")
    try:
        server.serve_forever()
    finally:
        _power.release()
        server.server_close()
        state = _config.load_state(workspace)
        if state.get("server", {}).get("pid") == os.getpid():
            state["server"] = None
            _config.save_state(workspace, state)


def child_command(workspace: Path, marker: str, command: str) -> list[str]:
    """The command that starts a background part of the server as this same package, with the marker that identifies it."""
    return [sys.executable, "-m", "atom_server", "--workspace", str(workspace), "--marker", marker, command]


def child_environment(base: dict[str, str] | None = None) -> dict[str, str]:
    """The environment of a background process: this package is found whatever the working directory is."""
    environment = dict(os.environ if base is None else base)
    root = str(Path(__file__).resolve().parents[1])
    environment["PYTHONPATH"] = root + (os.pathsep + environment["PYTHONPATH"] if environment.get("PYTHONPATH") else "")
    return environment


def cli_start(workspace: Path) -> int:
    config = _config.load_config(workspace)
    pairing_code, _ = _config.create_pairing(workspace)
    if not _status.server_running(config):
        marker = "atom-server-" + uuid.uuid4().hex; logs = workspace / "logs"; logs.mkdir(exist_ok=True)
        log = (logs / "atom.log").open("ab")
        creation = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        environment = child_environment(); environment["ATOM_PAIRING_CODE"] = pairing_code
        try:
            process = subprocess.Popen(child_command(workspace, marker, "__serve"), stdout=log, stderr=subprocess.STDOUT, creationflags=creation, env=environment)
        finally:
            log.close()
        state = _config.load_state(workspace); state["server"] = {"pid": process.pid, "marker": marker, "started_at": int(time.time())}; _config.save_state(workspace, state)
        for _ in range(40):
            if _status.server_running(config): break
            if process.poll() is not None: break
            time.sleep(.25)
    if not _status.server_running(config):
        print("Atom did not become ready. See logs/atom.log.", file=sys.stderr)
        return 1
    state = _config.load_state(workspace)
    bootstrap = state.get("bootstrap") if isinstance(state.get("bootstrap"), dict) else {}
    bootstrap_active = bootstrap.get("status") in ("starting", "running") and isinstance(bootstrap.get("pid"), int) and _processes.is_owned_process(bootstrap, bootstrap["pid"])
    if not bootstrap_active:
        logs = workspace / "logs"; logs.mkdir(exist_ok=True)
        log = (logs / "bootstrap.log").open("ab")
        marker = "atom-bootstrap-" + uuid.uuid4().hex
        creation = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        try:
            process = subprocess.Popen(child_command(workspace, marker, "__prepare"), stdout=log, stderr=subprocess.STDOUT, creationflags=creation, env=child_environment())
        finally:
            log.close()
        state = _config.load_state(workspace); state["bootstrap"] = {"status": "starting", "pid": process.pid, "marker": marker, "started_at": int(time.time()), "log": "logs/bootstrap.log"}; _config.save_state(workspace, state)
    print(server_message(config, workspace, pairing_code))
    return 0


def cli_stop(workspace: Path) -> int:
    state = _config.load_state(workspace); record = state.get("server")
    if not record:
        stopped, error = stop_hyperframes_processes(workspace)
        if not stopped:
            print(error or "Could not safely stop HyperFrames services.", file=sys.stderr)
            return 1
        print("Atom is not running.")
        return 0
    pid = record.get("pid")
    if not isinstance(pid, int) or not _processes.pid_alive(pid):
        stopped, error = stop_hyperframes_processes(workspace)
        if not stopped:
            print(error or "Could not safely stop HyperFrames services.", file=sys.stderr)
            return 1
        state["server"] = None; _config.save_state(workspace, state)
        print("Atom was not running. Removed stale state.")
        return 0
    if not _processes.is_owned_process(record, pid): print("Cannot verify Atom process ownership. No process was stopped.", file=sys.stderr); return 1
    hyperframes_stopped, hyperframes_error = stop_hyperframes_processes(workspace)
    if not hyperframes_stopped:
        print(hyperframes_error or "Could not safely stop HyperFrames services.", file=sys.stderr)
        return 1
    try: _deployment.stop_managed_runtime(workspace)
    except _config.AtomError: pass
    image_process = state.get("image_process") if isinstance(state.get("image_process"), dict) else None
    if image_process and isinstance(image_process.get("pid"), int) and _processes.is_owned_process(image_process, image_process["pid"], (state.get("image_runtime") or {}).get("executable")):
        if os.name == "nt": subprocess.run(["taskkill", "/PID", str(image_process["pid"]), "/T", "/F"], capture_output=True)
        else: os.kill(image_process["pid"], signal.SIGTERM)
    bootstrap = state.get("bootstrap") if isinstance(state.get("bootstrap"), dict) else None
    if bootstrap and isinstance(bootstrap.get("pid"), int) and _processes.is_owned_process(bootstrap, bootstrap["pid"]):
        if os.name == "nt": subprocess.run(["taskkill", "/PID", str(bootstrap["pid"]), "/T", "/F"], capture_output=True)
        else: os.kill(bootstrap["pid"], signal.SIGTERM)
    if os.name == "nt": subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    else: os.kill(pid, signal.SIGTERM)
    state["server"] = None; _config.save_state(workspace, state); print("Atom stopped."); return 0


def cli_status(workspace: Path) -> int:
    print(json.dumps(_status.node_status(workspace, _config.load_config(workspace)), indent=2))
    return 0


def cli_pair(workspace: Path) -> int:
    code, _ = _config.create_pairing(workspace)
    print(f"Pairing code: {code}\nThe code expires in 10 minutes and works once.\nOn the Mac: atom connect")
    return 0


def cli_revoke(workspace: Path, identifier: str) -> int:
    client = _config.revoke_client(workspace, identifier)
    print(json.dumps({"revoked": client}, indent=2))
    return 0


def cli_version(workspace: Path) -> int:
    print(f"{_config.SERVER_PACKAGE} {_config.SERVER_VERSION}")
    return 0




def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="atom"); parser.add_argument("--version", action="version", version=f"{_config.SERVER_PACKAGE} {_config.SERVER_VERSION}"); parser.add_argument("--workspace", type=Path, default=_config.default_workspace()); parser.add_argument("--marker", help=argparse.SUPPRESS)
    parser.add_argument("command", metavar="COMMAND", help="pair, revoke, start, status, stop, or version"); parser.add_argument("identifier", nargs="?"); args = parser.parse_args(argv)
    _config.initialize_workspace(args.workspace)
    if args.command not in {"pair", "revoke", "start", "stop", "status", "version", "__serve", "__prepare"}:
        parser.error(f"unknown command: {args.command}")
    if args.command == "revoke":
        if not args.identifier: parser.error("revoke requires a client name or ID")
        return cli_revoke(args.workspace, args.identifier)
    if args.command == "__serve":
        serve(args.workspace, marker=args.marker)
        return 0
    if args.command == "__prepare": _deployment.prepare_services(args.workspace); return 0
    return {"pair": cli_pair, "start": cli_start, "stop": cli_stop, "status": cli_status, "version": cli_version}[args.command](args.workspace)


if __name__ == "__main__":
    raise SystemExit(main())
