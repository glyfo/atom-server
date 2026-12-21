from __future__ import annotations

import ctypes
import hashlib
import hmac
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

from . import config as _config
from . import processes as _processes

_NVIDIA_INFO_LOCK = threading.Lock()
_NVIDIA_INFO_CACHE: dict[str, Any] = {"checked_at": 0.0, "value": None}
_RUNTIME_HELP_LOCK = threading.Lock()
_RUNTIME_HELP_CACHE: dict[str, str] = {}
def runtime_help_text(executable: str) -> str:
    key = str(Path(executable).resolve()).casefold()
    with _RUNTIME_HELP_LOCK:
        if key in _RUNTIME_HELP_CACHE:
            return _RUNTIME_HELP_CACHE[key]
        _, output = _config.run_command([executable, "--help"], timeout=15)
        _RUNTIME_HELP_CACHE[key] = output.casefold()
        return _RUNTIME_HELP_CACHE[key]


def supports_runtime_option(help_text: str, option: str) -> bool:
    return bool(re.search(re.escape(option.casefold()) + r"(?=$|[\s,=])", help_text))


def llama_tuning_args(model_profile: dict[str, Any], help_text: str, gpu_enabled: bool, fit_target_mb: int) -> tuple[list[str], dict[str, Any]]:
    args: list[str] = []
    tuning: dict[str, Any] = {"requested": dict(model_profile), "applied": {}, "unsupported": []}
    for option, key in (
        ("--ctx-size", "context_size"), ("--parallel", "parallel"),
        ("--flash-attn", "flash_attention"), ("--cache-type-k", "cache_type_k"),
        ("--cache-type-v", "cache_type_v"),
    ):
        value = model_profile.get(key)
        if value is None:
            continue
        if supports_runtime_option(help_text, option):
            args.extend([option, str(value)])
            tuning["applied"][key] = value
        else:
            tuning["unsupported"].append(key)
    if model_profile.get("mmproj_offload") is False:
        if supports_runtime_option(help_text, "--no-mmproj-offload"):
            args.append("--no-mmproj-offload")
            tuning["applied"]["mmproj_offload"] = False
        else:
            tuning["unsupported"].append("mmproj_offload")
    if gpu_enabled:
        fit_available = supports_runtime_option(help_text, "--fit")
        fit_target_available = supports_runtime_option(help_text, "--fit-target")
        if fit_available and fit_target_available:
            args.extend(["--fit", "on"])
            args.extend(["--fit-target", str(fit_target_mb)])
            tuning["applied"]["fit_target_mb"] = fit_target_mb
        elif supports_runtime_option(help_text, "--n-gpu-layers"):
            # Prefer CPU inference to taking unbudgeted memory from image work.
            args.extend(["--n-gpu-layers", "0"])
            tuning["applied"]["gpu_layers"] = 0
            if fit_available and not fit_target_available:
                tuning["unsupported"].append("fit_target_mb")
        else:
            raise _config.AtomError("Pinned llama.cpp binary exposes no verified GPU placement control", 503, "runtime_gpu_config_unsupported")
    else:
        if supports_runtime_option(help_text, "--n-gpu-layers"):
            args.extend(["--n-gpu-layers", "0"])
        if supports_runtime_option(help_text, "--fit"):
            args.extend(["--fit", "off"])
    if supports_runtime_option(help_text, "-lv"):
        args.extend(["-lv", "4"])
        tuning["applied"]["log_verbosity"] = 4
    elif supports_runtime_option(help_text, "--verbosity"):
        args.extend(["--verbosity", "4"])
        tuning["applied"]["log_verbosity"] = 4
    else:
        tuning["unsupported"].append("log_verbosity")
    return args, tuning


# The reasons for which the GPU lowers its clock (bits of `clocks_throttle_reasons.active`, from NVML). A laptop GPU that is hot or at its power cap draws a picture slower: this says which.
THROTTLE_REASONS = {0x1: "gpu_idle", 0x2: "applications_clocks_setting", 0x4: "software_power_cap", 0x8: "hardware_slowdown", 0x20: "software_thermal_slowdown", 0x40: "hardware_thermal_slowdown",
                    0x80: "hardware_power_brake_slowdown", 0x100: "display_clock_setting"}


def throttle_names(mask: int) -> list[str]:
    """The names of the reasons that a bitmask holds, without `gpu_idle` and `display_clock_setting`, which are not a slowdown of work."""
    return [name for bit, name in THROTTLE_REASONS.items() if mask & bit and name not in ("gpu_idle", "display_clock_setting")]


def gpu_telemetry() -> dict:
    """Temperature, power and clocks of the GPU now, and why it is slowed down if it is. Empty fields when the driver does not answer (an older driver has another name for the last one)."""
    empty: dict[str, Any] = {"temperature_c": None, "power_w": None, "sm_clock_mhz": None, "max_sm_clock_mhz": None, "throttle_reasons": None}
    for reasons in ("clocks_throttle_reasons.active", "clocks_event_reasons.active"):
        code, output = _config.run_command(["nvidia-smi", f"--query-gpu=temperature.gpu,power.draw,clocks.sm,clocks.max.sm,{reasons}", "--format=csv,noheader,nounits"], timeout=3)
        if code or not output:
            continue
        fields = [item.strip() for item in output.splitlines()[0].split(",")]
        if len(fields) < 5:
            continue

        def number(text: str) -> float | None:
            try:
                return float(text)
            except ValueError:
                return None

        try:
            mask = int(fields[4], 16) if fields[4].lower().startswith("0x") else int(fields[4])
        except ValueError:
            mask = None
        return {"temperature_c": number(fields[0]), "power_w": number(fields[1]), "sm_clock_mhz": number(fields[2]), "max_sm_clock_mhz": number(fields[3]), "throttle_reasons": throttle_names(mask) if mask is not None else None}
    return empty


def nvidia_info() -> dict:
    now = time.monotonic()
    with _NVIDIA_INFO_LOCK:
        cached = _NVIDIA_INFO_CACHE.get("value")
        if isinstance(cached, dict) and now - float(_NVIDIA_INFO_CACHE.get("checked_at", 0.0)) < _config.GPU_SAMPLE_INTERVAL_SECONDS:
            return {**cached, "processes": [dict(item) for item in cached.get("processes", [])]}
        code, output = _config.run_command(["nvidia-smi", "--query-gpu=name,memory.total,memory.free,driver_version,utilization.gpu,memory.used", "--format=csv,noheader,nounits"])
        if code or not output:
            result = {"available": False, "name": None, "memory_total_mb": None, "memory_free_mb": None, "driver_version": None, "utilization_gpu_percent": None, "memory_used_mb": None, "process_query_supported": False, "processes": []}
        else:
            fields = [item.strip() for item in output.splitlines()[0].split(",")]
            try:
                result = {"available": True, "name": fields[0], "memory_total_mb": int(fields[1]), "memory_free_mb": int(fields[2]), "driver_version": fields[3], "utilization_gpu_percent": int(fields[4]) if len(fields) > 4 and fields[4].isdigit() else None, "memory_used_mb": int(fields[5]) if len(fields) > 5 and fields[5].isdigit() else None, "process_query_supported": False, "processes": []}
                process_code, process_output = _config.run_command(["nvidia-smi", "--query-compute-apps=pid,process_name,used_memory", "--format=csv,noheader,nounits"], timeout=2)
                if not process_code:
                    result["process_query_supported"] = True
                    for line in process_output.splitlines():
                        pieces = [item.strip() for item in line.split(",", 2)]
                        if len(pieces) != 3:
                            continue
                        try:
                            pid = int(pieces[0])
                        except ValueError:
                            continue
                        try:
                            memory_mb = int(pieces[2])
                        except ValueError:
                            memory_mb = None
                        result["processes"].append({"pid": pid, "name": pieces[1], "memory_used_mb": memory_mb})
            except (IndexError, ValueError):
                result = {"available": False, "name": None, "memory_total_mb": None, "memory_free_mb": None, "driver_version": None, "utilization_gpu_percent": None, "memory_used_mb": None, "process_query_supported": False, "processes": []}
        if result.get("available"):
            result.update(gpu_telemetry())
        _NVIDIA_INFO_CACHE["checked_at"] = now
        _NVIDIA_INFO_CACHE["value"] = result
        return {**result, "processes": [dict(item) for item in result.get("processes", [])]}


def attribute_gpu_processes(workspace: Path, gpu: dict[str, Any]) -> dict[str, Any]:
    """Attach Atom ownership to GPU PIDs without guessing about unrelated use."""
    if not gpu.get("process_query_supported"):
        return {**gpu, "processes": [], "process_attribution": "unavailable"}
    state = _config.load_state(workspace)
    owners: dict[int, dict[str, Any]] = {}
    for key, owner in (("runtime_process", "llama.cpp"), ("image_process", "stable-diffusion.cpp")):
        record = state.get(key)
        if isinstance(record, dict) and isinstance(record.get("pid"), int):
            owners[record["pid"]] = {"atom_service": owner, "model": record.get("model") or record.get("profile")}
    try:
        records = json.loads((workspace / "hyperframes-processes.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        records = {}
    if isinstance(records, dict):
        for provider, record in records.items():
            if isinstance(record, dict) and isinstance(record.get("pid"), int):
                owners[record["pid"]] = {"atom_service": "hyperframes", "provider": provider}
    processes = []
    for item in gpu.get("processes", []):
        process = dict(item)
        owner = owners.get(process.get("pid"))
        process["atom"] = owner if owner else None
        processes.append(process)
    attribution = "pid_match" if processes else "no_compute_processes_reported"
    return {**gpu, "processes": processes, "process_attribution": attribution}


def _telemetry_summary(samples: list[dict[str, Any]]) -> dict[str, Any]:
    """What the temperature, the clock, the power and the slowdowns were while the work lasted: the answer to "why was this picture slower than the last one"."""
    temperatures = [item["temperature_c"] for item in samples if isinstance(item.get("temperature_c"), (int, float))]
    clocks = [item["sm_clock_mhz"] for item in samples if isinstance(item.get("sm_clock_mhz"), (int, float))]
    powers = [item["power_w"] for item in samples if isinstance(item.get("power_w"), (int, float))]
    reasons = sorted({reason for item in samples for reason in (item.get("throttle_reasons") or [])})
    return {"peak_temperature_c": max(temperatures) if temperatures else None, "min_sm_clock_mhz": min(clocks) if clocks else None, "mean_sm_clock_mhz": round(sum(clocks) / len(clocks)) if clocks else None,
            "max_sm_clock_mhz": next((item["max_sm_clock_mhz"] for item in reversed(samples) if isinstance(item.get("max_sm_clock_mhz"), (int, float))), None),
            "max_power_w": max(powers) if powers else None, "throttle_reasons_seen": reasons}


def summarize_gpu_samples(samples: list[dict[str, Any]]) -> dict[str, Any]:
    if not samples:
        return {"available": False, "samples": 0}
    process_peaks: dict[int, dict[str, Any]] = {}
    for sample in samples:
        for process in sample.get("processes", []):
            pid = process.get("pid")
            used_mb = process.get("memory_used_mb")
            if not isinstance(pid, int) or not isinstance(used_mb, int):
                continue
            record = process_peaks.setdefault(pid, {
                "pid": pid, "name": process.get("name"), "atom": process.get("atom"),
                "peak_memory_used_mb": used_mb,
            })
            record["peak_memory_used_mb"] = max(record["peak_memory_used_mb"], used_mb)
            if process.get("atom") is not None:
                record["atom"] = process["atom"]
    return {
        "available": True,
        "name": samples[-1].get("name"),
        "samples": len(samples),
        "peak_utilization_gpu_percent": max((item.get("utilization_gpu_percent") or 0) for item in samples),
        "peak_memory_used_mb": max((item.get("memory_used_mb") or 0) for item in samples),
        **_telemetry_summary(samples),
        "min_memory_free_mb": min((item.get("memory_free_mb") or 0) for item in samples),
        "driver_version": samples[-1].get("driver_version"),
        "process_attribution": samples[-1].get("process_attribution", "not_sampled"),
        "processes": sorted(process_peaks.values(), key=lambda item: item["pid"]),
    }


def capture_gpu_sample(workspace: Path) -> dict[str, Any]:
    return attribute_gpu_processes(workspace, nvidia_info())


def find_llama_server(config: dict, workspace: Path) -> str | None:
    candidate = config["runtime"].get("executable", "auto")
    if candidate != "auto" and Path(candidate).is_file():
        return str(Path(candidate))
    runtime_definition = config.get("deployments", {}).get("runtimes", {}).get("llama.cpp", {})
    version = runtime_definition.get("version") if isinstance(runtime_definition, dict) else None
    if isinstance(version, str):
        pinned = workspace / "runtimes" / version
        for executable in pinned.rglob("llama-server.exe") if pinned.exists() else ():
            return str(executable)
        for executable in pinned.rglob("llama-server") if pinned.exists() else ():
            return str(executable)
    registered = _config.load_state(workspace).get("runtime", {}) or {}
    path = registered.get("executable")
    if path and Path(path).is_file() and (not version or registered.get("version") == version):
        return path
    return None


def runtime_request(config: dict, method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    endpoint = config["runtime"]["endpoint"].rstrip("/") + path
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(endpoint, data=data, method=method, headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(request, timeout=300 if path in ("/v1/chat/completions", "/v1/systemone") else _config.RUNTIME_TIMEOUT) as response:
            body = response.read(_config.MAX_BODY + 1)
            if len(body) > _config.MAX_BODY:
                raise _config.AtomError("Runtime response exceeds limit", 502, "runtime_response_too_large")
            return response.status, json.loads(body or b"{}")
    except urllib.error.HTTPError as error:
        try:
            details = json.loads(error.read(_config.MAX_BODY))
        except (json.JSONDecodeError, OSError):
            details = {"error": {"message": str(error)}}
        return error.code, details
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise _config.AtomError(f"llama-server is unavailable: {error}", 503, "runtime_unavailable") from error


def runtime_probe(config: dict) -> dict[str, Any]:
    endpoint = urllib.parse.urlparse(str(config["runtime"]["endpoint"]))
    host = endpoint.hostname or "127.0.0.1"
    port = endpoint.port or (443 if endpoint.scheme == "https" else 80)
    result: dict[str, Any] = {"endpoint": f"{host}:{port}", "port_open": False, "health": False, "models": False, "model_ids": [], "error": None}
    try:
        with socket.create_connection((host, port), timeout=2):
            result["port_open"] = True
    except OSError as error:
        result["error"] = str(error)
        return result
    try:
        status, _ = runtime_request(config, "GET", "/health")
        result["health"] = 200 <= status < 300
    except (_config.AtomError, OSError) as error:
        result["error"] = str(error)
    try:
        status, body = runtime_request(config, "GET", "/v1/models")
        result["models"] = 200 <= status < 500
        if result["models"]:
            result["model_ids"] = [str(item.get("id")) for item in body.get("data", []) if isinstance(item, dict) and isinstance(item.get("id"), str)]
    except (_config.AtomError, OSError) as error:
        result["error"] = str(error)
    return result


def runtime_connected(config: dict) -> bool:
    """The model API is the readiness check used for inference requests."""
    return bool(runtime_probe(config)["models"])


def runtime_ready_for_model(probe: dict[str, Any], model: str) -> bool:
    return bool(probe.get("port_open") and probe.get("health") and model in probe.get("model_ids", []))


def image_request(config: dict, method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    endpoint = str(config["image"]["endpoint"]).rstrip("/") + path
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(endpoint, data=data, method=method, headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(request, timeout=7200) as response:
            raw = response.read(_config.MAX_MEDIA_RESPONSE + 1)
            if len(raw) > _config.MAX_MEDIA_RESPONSE:
                raise _config.AtomError("stable-diffusion.cpp response exceeds the media limit", 502, "media_response_too_large")
            return response.status, json.loads(raw or b"{}")
    except urllib.error.HTTPError as error:
        try: return error.code, json.loads(error.read(1024 * 1024) or b"{}")
        except (json.JSONDecodeError, OSError): return error.code, {"error": str(error)}
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise _config.AtomError(f"stable-diffusion.cpp is unavailable: {error}", 503, "image_runtime_unavailable") from error


def refresh_image_model_catalog(config: dict) -> None:
    """Make newly provisioned image/video components visible to sdcpp."""
    status, response = image_request(config, "POST", "/sdcpp/v1/models/refresh", {})
    if status < 200 or status >= 300:
        raise _config.AtomError(
            f"stable-diffusion.cpp could not refresh its model catalog: {response}",
            502,
            "image_catalog_refresh_failed",
        )
    errors = response.get("errors", []) if isinstance(response, dict) else []
    if errors:
        raise _config.AtomError(
            f"stable-diffusion.cpp found errors while refreshing its model catalog: {errors}",
            502,
            "image_catalog_refresh_failed",
        )
    _config.log_event("stable-diffusion model catalog refreshed")


def image_probe(config: dict) -> dict[str, Any]:
    parsed = urllib.parse.urlparse(str(config["image"]["endpoint"]))
    host, port = parsed.hostname or "127.0.0.1", parsed.port or 80
    result = {"endpoint": f"{host}:{port}", "port_open": False, "model_api": False, "models": [], "error": None}
    try:
        with socket.create_connection((host, port), timeout=2): result["port_open"] = True
        status, body = image_request(config, "GET", "/v1/models")
        result["model_api"] = 200 <= status < 300
        result["models"] = [str(item.get("id")) for item in body.get("data", []) if isinstance(item, dict) and item.get("id")]
    except (_config.AtomError, OSError) as error:
        result["error"] = str(error)
    return result


def image_model_catalog_paths(config: dict) -> set[str] | None:
    """Return the model files indexed by stable-diffusion.cpp, if available."""
    status, response = image_request(config, "GET", "/sdcpp/v1/model-files")
    if not 200 <= status < 300 or not isinstance(response, dict) or not isinstance(response.get("files"), list):
        return None
    paths = set()
    for item in response["files"]:
        if not isinstance(item, dict):
            continue
        relative = item.get("relative_path", item.get("id"))
        if isinstance(relative, str):
            paths.add(relative.replace("\\", "/").lstrip("/"))
    return paths


def video_profile_catalogued(config: dict, profile_id: str, catalog_paths: set[str] | None) -> bool:
    if catalog_paths is None:
        return False
    profile = config.get("video", {}).get("profiles", {}).get(profile_id)
    components = profile.get("components") if isinstance(profile, dict) else None
    if not isinstance(components, dict) or not components:
        return False
    for definition in components.values():
        destination = definition.get("destination") if isinstance(definition, dict) else None
        if not isinstance(destination, str):
            return False
        relative = Path(destination).as_posix()
        if relative.startswith("models/"):
            relative = relative[len("models/"):]
        if relative not in catalog_paths:
            return False
    return True


def start_image_runtime(workspace: Path, config: dict, components: dict[str, Path]) -> dict:
    probe = image_probe(config)
    state = _config.load_state(workspace)
    active = state.get("image_process") if isinstance(state.get("image_process"), dict) else None
    desired_profile = config["image"]["default_profile"]
    if probe["model_api"] and probe["models"] and active and active.get("profile") == desired_profile:
        return {"reused": True, "probe": probe}
    if probe["model_api"] and probe["models"] and active and active.get("profile") != desired_profile:
        pid = active.get("pid")
        expected = (state.get("image_runtime") or {}).get("executable")
        if not isinstance(pid, int) or not _processes.is_owned_process(active, pid, expected):
            raise _config.AtomError("An image server with a different model profile is already running and Atom cannot safely replace it", 409, "image_profile_busy")
        if os.name == "nt": subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        else: os.kill(pid, signal.SIGTERM)
        state["image_process"] = None; _config.save_state(workspace, state)
    elif probe["model_api"] and probe["models"] and not active:
        raise _config.AtomError("An unmanaged image server is already using the image endpoint; Atom cannot confirm which profile it loaded", 409, "image_profile_busy")
    runtime = state.get("image_runtime") or {}
    executable = runtime.get("executable")
    if not executable or not Path(executable).is_file():
        raise _config.AtomError("sd-server.exe is not installed", 503, "image_runtime_unavailable")
    endpoint = urllib.parse.urlparse(config["image"]["endpoint"])
    help_text = runtime_help_text(executable)
    command = [executable, "--diffusion-model", str(components["diffusion_model"]), "--vae", str(components["vae"]), "--listen-ip", "127.0.0.1", "--listen-port", str(endpoint.port or 7861), "--cfg-scale", "1.0", "--steps", "4", "--clip-on-cpu", "--flash-attn", "off,diffusion=on"]
    command.append("--offload-to-cpu")
    live_vram_supported = supports_runtime_option(help_text, "--max-vram")
    vae_tiling_supported = supports_runtime_option(help_text, "--vae-tiling")
    if live_vram_supported:
        command.extend(["--max-vram", "0"])
    if vae_tiling_supported:
        command.append("--vae-tiling")
    if "clip_l" in components: command.extend(["--clip_l", str(components["clip_l"])])
    if "t5xxl" in components: command.extend(["--t5xxl", str(components["t5xxl"])])
    if "llm" in components: command.extend(["--llm", str(components["llm"])])
    _config.log_event("starting stable-diffusion.cpp", profile=desired_profile, memory_policy="live-VRAM, VAE tiling, and CPU weight offload" if live_vram_supported and vae_tiling_supported else "CPU weight offload with supported memory controls", live_vram_option=live_vram_supported, vae_tiling_available=vae_tiling_supported, vae_tiling_enabled=vae_tiling_supported, image_reserve_mb=int(config.get("gpu", {}).get("image_reserve_memory_mb", 2304)))
    log_path = workspace / "logs" / "stable-diffusion.log"; log_path.parent.mkdir(exist_ok=True)
    with log_path.open("ab") as log:
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0) if os.name == "nt" else 0
        process = subprocess.Popen(command, cwd=str(workspace), stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=flags)
    service_started = time.monotonic()
    state["image_process"] = {"pid": process.pid, "marker": Path(executable).name, "executable": str(Path(executable).resolve()), "profile": desired_profile, "log": "logs/stable-diffusion.log", "started_at": int(time.time()), "live_vram_option": live_vram_supported, "vae_tiling_available": vae_tiling_supported}; _config.save_state(workspace, state)
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        probe = image_probe(config)
        if probe["model_api"] and probe["models"]:
            state = _config.load_state(workspace)
            state["image_process"]["startup_elapsed_ms"] = round((time.monotonic() - service_started) * 1000)
            _config.save_state(workspace, state)
            _config.log_event("stable-diffusion.cpp ready", profile=desired_profile, pid=process.pid, startup_elapsed_ms=state["image_process"]["startup_elapsed_ms"], live_vram_option=live_vram_supported)
            return {**state["image_process"], "probe": probe}
        if process.poll() is not None: break
        time.sleep(1)
    raise _config.AtomError("stable-diffusion.cpp did not load the image profile. See logs/stable-diffusion.log.", 503, "image_runtime_unavailable")


def discover_system(config: dict, workspace: Path) -> dict:
    usage = shutil.disk_usage(workspace)
    gpu = attribute_gpu_processes(workspace, nvidia_info())
    llama = find_llama_server(config, workspace)
    return {
        "id": config["id"], "package": _config.SERVER_PACKAGE, "version": _config.SERVER_VERSION, "platform": "windows" if os.name == "nt" else sys.platform,
        "windows_version": platform.version() if os.name == "nt" else None,
        "python_version": platform.python_version(), "cpu": platform.processor() or platform.machine(), "cpu_count": os.cpu_count(),
        "ram_mb": _ram_mb(), "disk_free_mb": usage.free // 1024 // 1024, "gpu": gpu,
        "software": {"python": {"available": sys.version_info >= (3, 10)}, "llama-server": {"available": bool(llama), "path": llama, "acceleration": llama_acceleration_status(config, workspace)}, "runtime": {"connected": runtime_connected(config)}},
    }


def llama_acceleration_status(config: dict, workspace: Path) -> dict[str, Any]:
    """Report CUDA only when the current llama-server log proves layer offload."""
    requested = bool(config.get("gpu", {}).get("enabled"))
    state = _config.load_state(workspace)
    process = state.get("runtime_process") if isinstance(state.get("runtime_process"), dict) else {}
    log_path = workspace / "logs" / "llama-server.log"
    log_text = ""
    try:
        with log_path.open("rb") as source:
            offset = process.get("log_offset")
            if isinstance(offset, int) and offset >= 0:
                source.seek(offset)
                log_text = source.read(8 * 1024 * 1024).decode("utf-8", errors="replace")
            else:
                # Legacy process records have no byte offset. Use only the latest
                # startup block instead of mistaking an older run for evidence.
                log_text = source.read()[-8 * 1024 * 1024:].decode("utf-8", errors="replace")
                starts = [match.start() for match in re.finditer(r"llama[_ ]server: initializing", log_text, re.IGNORECASE)]
                if starts:
                    log_text = log_text[starts[-1]:]
    except OSError:
        pass
    offload = re.findall(r"offloaded\s+(\d+)\s*/\s*(\d+)\s+layers?\s+to\s+(?:GPU|CUDA\d*)", log_text, re.IGNORECASE)
    device_match = re.search(r"Device\s+\d+\s*:\s*(NVIDIA[^,\r\n]+)", log_text, re.IGNORECASE)
    cuda_seen = bool(re.search(r"ggml_cuda_init|CUDA\d*\s+model buffer|CUDA\s+devices?", log_text, re.IGNORECASE)) or bool(device_match)
    if not requested:
        status, reason = "cpu", "GPU inference is disabled in the server configuration."
    elif offload and int(offload[-1][0]) > 0 and cuda_seen:
        status, reason = "gpu", None
    elif offload and int(offload[-1][0]) == 0:
        status, reason = "cpu", "llama.cpp reports no layers offloaded to CUDA."
    elif offload:
        status, reason = "unknown", "llama.cpp reported layer placement, but its CUDA initialization was not visible in the active log."
    else:
        status, reason = "unknown", "The active llama-server log has no layer-offload result yet."
    return {
        "status": status,
        "requested": requested,
        "device": (device_match.group(1).strip() if device_match else "NVIDIA CUDA") if status == "gpu" else None,
        "offloaded_layers": f"{offload[-1][0]}/{offload[-1][1]}" if offload else None,
        "fit_target_mb": process.get("fit_target_mb"),
        "startup_elapsed_ms": process.get("startup_elapsed_ms"),
        "tuning": process.get("tuning"),
        "reason": reason,
    }


def _ram_mb() -> int | None:
    if os.name == "nt":
        class MemoryStatus(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong), ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        status = MemoryStatus(); status.dwLength = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.ullTotalPhys // 1024 // 1024
    return None


def verify_checksum(path: Path, expected: str) -> bool:
    if len(expected) != 64 or any(char not in "0123456789abcdef" for char in expected.lower()):
        return False
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return hmac.compare_digest(digest.hexdigest(), expected.lower())


def safe_extract_zip(archive: Path, destination: Path) -> bool:
    destination = destination.resolve()
    try:
        with zipfile.ZipFile(archive) as bundle:
            for member in bundle.infolist():
                target = (destination / member.filename).resolve()
                if target != destination and destination not in target.parents:
                    return False
            bundle.extractall(destination)
    except (OSError, zipfile.BadZipFile):
        return False
    return True


def valid_model_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 4 and path.open("rb").read(4) == b"GGUF"
    except OSError:
        return False


