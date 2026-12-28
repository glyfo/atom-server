from __future__ import annotations

import socket
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import config as _config
from . import system as _system
from .voice_runtime import VoiceRuntimeManager


def server_running(config: dict) -> bool:
    try:
        health_host = "127.0.0.1" if config["host"] in ("0.0.0.0", "::") else config["host"]
        request = urllib.request.Request(f"http://{health_host}:{config['port']}/health", headers={"Authorization": "Bearer invalid"})
        urllib.request.urlopen(request, timeout=1)
    except urllib.error.HTTPError as error: return error.code == 401
    except OSError: return False
    return True


def mac_connection_urls(config: dict) -> list[str]:
    host, port = str(config["host"]), int(config["port"])
    if host not in ("0.0.0.0", "::"):
        return [f"http://{host}:{port}"]
    addresses = set()
    try:
        for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM):
            address = item[4][0]
            if not address.startswith("127."):
                addresses.add(address)
    except OSError:
        pass
    if not addresses:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect(("8.8.8.8", 80))
                address = probe.getsockname()[0]
                if not address.startswith("127."):
                    addresses.add(address)
        except OSError:
            pass
    return [f"http://{address}:{port}" for address in sorted(addresses)]


SETUP_DONE = ("ready", "complete", "completed")


def status_entry(ready: bool, bootstrap: dict, detail: str, on_demand: bool = False) -> dict[str, str]:
    """`on_demand` is for a service that the server starts by itself when a request needs it (the text runtime, which an image releases to free GPU memory): once the setup is done, a stopped one is `idle`, not broken."""
    if ready:
        return {"status": "ready"}
    state = str(bootstrap.get("status", "not_started"))
    if state in SETUP_DONE and on_demand:
        return {"status": "idle", "detail": "Not running: the first request starts it."}
    if state in ("starting", "running"):
        return {"status": "preparing", "detail": "Atom is preparing this service."}
    if state == "failed":
        return {"status": "failed", "detail": str(bootstrap.get("detail", detail))}
    return {"status": "stopped", "detail": detail}


def capability_status(service: dict[str, str], name: str) -> dict[str, str]:
    if service["status"] == "ready":
        return {"status": "ready"}
    if service["status"] == "idle":
        return {"status": "idle", "detail": service["detail"]}
    if service["status"] == "preparing":
        return {"status": "preparing", "detail": "Atom is preparing the required service."}
    return {"status": "blocked", "detail": service.get("detail", f"The {name} service is not ready.")}


def video_profile_is_ready(state: dict[str, Any], profile_id: str, allow_legacy_default: bool = False) -> bool:
    if not profile_id:
        return False
    registered = state.get("video_profiles") if isinstance(state.get("video_profiles"), dict) else {}
    profile_state = registered.get(profile_id)
    legacy = state.get("video_profile") if isinstance(state.get("video_profile"), dict) else {}
    if not isinstance(profile_state, dict) and (legacy.get("id") == profile_id or (allow_legacy_default and legacy.get("id") is None)):
        profile_state = legacy
    if not isinstance(profile_state, dict) or not profile_state.get("ready"):
        return False
    components = profile_state.get("components", {})
    return isinstance(components, dict) and all(Path(str(path)).is_file() for path in components.values())


def node_status(workspace: Path, config: dict) -> dict[str, Any]:
    state = _config.load_state(workspace)
    bootstrap = state.get("bootstrap") if isinstance(state.get("bootstrap"), dict) else {"status": "not_started"}
    probe = _system.runtime_probe(config)
    text = status_entry(bool(probe["port_open"] and probe["health"] and probe["models"]), bootstrap, "Text generation is not running.", on_demand=True)
    image_probe_result = _system.image_probe(config)
    image = status_entry(bool(image_probe_result["model_api"] and image_probe_result["models"]), bootstrap, "Image generation is not running.")
    video_config = config.get("video", {})
    video_id = str(video_config.get("default_profile", ""))
    image_video_id = str(video_config.get("image_to_video_profile", ""))
    diffusion_runtime_ready = bool(image_probe_result["model_api"] and image_probe_result["models"])
    catalog_paths = _system.image_model_catalog_paths(config) if diffusion_runtime_ready else None
    video_enabled = bool(video_config.get("enabled", False))
    if video_enabled:
        video = status_entry(diffusion_runtime_ready and video_profile_is_ready(state, video_id, allow_legacy_default=True) and _system.video_profile_catalogued(config, video_id, catalog_paths), bootstrap, "Text-to-video is not installed or registered with stable-diffusion.cpp.")
        image_video = status_entry(diffusion_runtime_ready and video_profile_is_ready(state, image_video_id) and _system.video_profile_catalogued(config, image_video_id, catalog_paths), bootstrap, "Image-to-video is not installed or registered with stable-diffusion.cpp.")
    else:
        video = {"status": "blocked", "detail": "Video model provisioning is disabled in Atom configuration."}
        image_video = video
    capabilities = {
        "text": capability_status(text, "text"),
        "code": capability_status(text, "text"),
        "decision": capability_status(text, "text"),
        "extraction": capability_status(text, "text"),
        "image": capability_status(image, "image"),
        "video": capability_status(video, "video"),
        "text_to_video": capability_status(video, "text-to-video"),
        "image_to_video": capability_status(image_video, "image-to-video"),
    }
    voice = VoiceRuntimeManager(workspace).status()
    voice_service = {"status": "ready" if voice["ready"] else "blocked", "detail": str(voice.get("detail") or "")}
    capabilities["voice"] = capability_status(voice_service, "voice synthesis")
    capabilities["transcription"] = capability_status(voice_service, "speech transcription")
    addresses = mac_connection_urls(config)
    report = {
        "server": {"status": "running" if server_running(config) else "stopped", "version": _config.SERVER_VERSION, "address": addresses[0] if addresses else None},
        "capabilities": {name: capability["status"] for name, capability in capabilities.items()},
        "inference": {"text_acceleration": _system.llama_acceleration_status(config, workspace)},
    }
    return report


