from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import subprocess
import time
import uuid
from pathlib import Path

from . import __version__

SERVER_PACKAGE = "atom-server"
SERVER_VERSION: str = __version__

API_VERSION = "1"
IMAGE_JOB_SECONDS = 900.0
WATCHDOG_SECONDS = 10.0
MAX_BODY = 32 * 1024 * 1024
MAX_SKILL_BODY = 96 * 1024 * 1024
# 256 MiB MP4s are base64 encoded in the HyperFrames skill response.
MAX_MEDIA_RESPONSE = 384 * 1024 * 1024
MAX_INIT_IMAGE_BYTES = 12 * 1024 * 1024
RUNTIME_TIMEOUT = 30
GPU_SAMPLE_INTERVAL_SECONDS = 0.5
RESPONSE_SOCKET_TIMEOUT_SECONDS = 300
PAIRING_TTL_SECONDS = 600
PAIRING_CODE_LENGTH = 4
PAIRING_MAX_ATTEMPTS = 5
DEFAULT_CONFIG = {
    "id": "atom-01", "host": "0.0.0.0", "port": 9077, "default_model": "lfm3-1.7b",
    "runtime": {
        "type": "llama.cpp", "executable": "auto", "endpoint": "http://127.0.0.1:8080", "managed": False,
        "model_profiles": {
            "lfm3-1.7b": {"context_size": 8192, "parallel": 1, "flash_attention": "on", "cache_type_k": "q8_0", "cache_type_v": "q8_0", "mmproj_offload": False},
            "d1-3b": {"context_size": 8192, "parallel": 1, "flash_attention": "on", "cache_type_k": "q8_0", "cache_type_v": "q8_0", "mmproj_offload": True},
            "nuextract-2.0-2b": {"context_size": 8192, "parallel": 1, "flash_attention": "on", "cache_type_k": "q8_0", "cache_type_v": "q8_0", "mmproj_offload": True},
        },
    },
    "image": {"default_profile": "z-image-turbo-q4", "endpoint": "http://127.0.0.1:7861", "profiles": {}},
    "video": {"enabled": False, "default_profile": "wan21-t2v-1.3b-q4", "image_to_video_profile": "wan21-vace-1.3b-q4km", "profiles": {}},
    "gpu": {"enabled": True, "max_active_runtimes": 1, "minimum_free_memory_mb": 1280, "image_reserve_memory_mb": 2304, "max_graphics_jobs": 1},
    "graphics": {"runtime": "playwright-1.56.0", "renderer": "WebGL2/ANGLE-D3D11", "max_frames": 48},
    "hyperframes": {"node_executable": "", "version": "0.10.15", "max_archive_bytes": 67108864, "max_output_bytes": 67108864},
    "models": {"agent": "lfm3-1.7b", "code": "lfm3-1.7b", "decision": ["d1-3b"], "extraction": "nuextract-2.0-2b"},
    "deployments": {"runtimes": {}, "models": {}},
}


class AtomError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = "invalid_request"):
        super().__init__(message)
        self.status, self.code = status, code


def log_event(event: str, **fields: object) -> None:
    """Write an operational event without exposing credentials or request data."""
    details = " ".join(f"{key}={value}" for key, value in fields.items())
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{timestamp}] {event}" + (f" {details}" if details else ""), flush=True)


def default_workspace() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "Atom"
    return Path(os.environ.get("ATOM_HOME", Path.home() / ".atom"))


def atomic_write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def merge_defaults(value: dict, defaults: dict) -> dict:
    output = defaults.copy()
    for key, item in value.items():
        output[key] = merge_defaults(item, output[key]) if isinstance(item, dict) and isinstance(output.get(key), dict) else item
    return output


def bundled_config() -> dict:
    path = Path(__file__).with_name("atom.json")
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return DEFAULT_CONFIG.copy()


def initialize_workspace(workspace: Path) -> None:
    for name in ("runtimes", "models", "logs"):
        (workspace / name).mkdir(parents=True, exist_ok=True)
    config = workspace / "atom.json"
    if not config.exists():
        atomic_write(config, bundled_config())
    credentials = workspace / "credentials.json"
    if not credentials.exists():
        atomic_write(credentials, {"tokens": {}, "pairing": None, "created_at": int(time.time())})
        if os.name == "nt":
            subprocess.run(["icacls", str(credentials), "/inheritance:r", "/grant:r", f"{os.environ.get('USERNAME', '')}:R"], capture_output=True)
    if not (workspace / "state.json").exists():
        atomic_write(workspace / "state.json", {"server": None, "runtime": None, "models": {}, "jobs": {}})


def load_config(workspace: Path) -> dict:
    initialize_workspace(workspace)
    try:
        defaults = bundled_config()
        config = merge_defaults(json.loads((workspace / "atom.json").read_text(encoding="utf-8")), defaults)
        for kind in ("image", "video"):
            configured = config.get(kind, {})
            profiles = configured.get("profiles", {})
            default_profile = configured.get("default_profile")
            fallback = defaults.get(kind, {}).get("default_profile")
            if default_profile not in profiles and fallback in profiles:
                configured["default_profile"] = fallback
        return config
    except (OSError, json.JSONDecodeError) as error:
        raise AtomError(f"Cannot read atom.json: {error}", 500, "configuration_error") from error


def credentials_path(workspace: Path) -> Path:
    return workspace / "credentials.json"


def secret_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def save_credentials(workspace: Path, credentials: dict) -> None:
    atomic_write(credentials_path(workspace), credentials)


def load_credentials(workspace: Path) -> dict:
    initialize_workspace(workspace)
    try:
        value = json.loads(credentials_path(workspace).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise AtomError(f"Cannot read credentials: {error}", 500, "credentials_error") from error
    if isinstance(value.get("token"), str) and len(value["token"]) >= 24:
        token = value.pop("token")
        value["tokens"] = {"legacy": {"name": "legacy", "token_hash": secret_hash(token), "created_at": value.get("created_at", int(time.time()))}}
        value["pairing"] = None
        save_credentials(workspace, value)
    if not isinstance(value.get("tokens"), dict):
        raise AtomError("Credentials contain no valid client tokens", 500, "credentials_error")
    if "pairing" not in value:
        value["pairing"] = None
        save_credentials(workspace, value)
    return value


def token_is_valid(credentials: dict, token: str) -> bool:
    if len(token) < 24:
        return False
    digest = secret_hash(token)
    return any(hmac.compare_digest(digest, str(item.get("token_hash", ""))) for item in credentials["tokens"].values() if isinstance(item, dict))


def create_pairing(workspace: Path) -> tuple[str, int]:
    credentials = load_credentials(workspace)
    code = f"{secrets.randbelow(10**PAIRING_CODE_LENGTH):0{PAIRING_CODE_LENGTH}d}"
    expires_at = int(time.time()) + PAIRING_TTL_SECONDS
    credentials["pairing"] = {"code_hash": secret_hash(code), "code_length": PAIRING_CODE_LENGTH, "attempts": 0, "expires_at": expires_at, "created_at": int(time.time())}
    save_credentials(workspace, credentials)
    return code, expires_at


def consume_pairing(workspace: Path, code: str, name: str, address: str) -> tuple[str, dict]:
    credentials = load_credentials(workspace)
    pairing = credentials.get("pairing")
    code_length = pairing.get("code_length", 10) if isinstance(pairing, dict) else 10
    normalized_code = code.strip() if code_length == PAIRING_CODE_LENGTH else code.replace("-", "").upper()
    if not isinstance(pairing, dict) or not isinstance(pairing.get("expires_at"), int):
        raise AtomError("No active pairing code", 401, "pairing_unavailable")
    if pairing["expires_at"] < int(time.time()):
        credentials["pairing"] = None
        save_credentials(workspace, credentials)
        raise AtomError("Pairing code has expired", 401, "pairing_expired")
    format_valid = len(normalized_code) == code_length and (code_length != PAIRING_CODE_LENGTH or normalized_code.isdigit())
    valid_code = format_valid and hmac.compare_digest(secret_hash(normalized_code), str(pairing.get("code_hash", "")))
    if not valid_code:
        attempts = int(pairing.get("attempts", 0)) + 1
        if code_length == PAIRING_CODE_LENGTH:
            if attempts >= PAIRING_MAX_ATTEMPTS:
                credentials["pairing"] = None
            else:
                pairing["attempts"] = attempts
                credentials["pairing"] = pairing
            save_credentials(workspace, credentials)
        raise AtomError("Pairing code is invalid", 401, "pairing_invalid")
    client_name = name.strip()
    if not 1 <= len(client_name) <= 64 or any(char.isspace() and char in "\r\n" for char in client_name):
        raise AtomError("Client name must contain 1 to 64 characters")
    token = secrets.token_urlsafe(32)
    client_id = "client-" + uuid.uuid4().hex[:12]
    client = {"id": client_id, "name": client_name, "token_hash": secret_hash(token), "created_at": int(time.time()), "address": address}
    credentials["tokens"][client_id] = client
    credentials["pairing"] = None
    save_credentials(workspace, credentials)
    return token, {key: value for key, value in client.items() if key != "token_hash"}


def revoke_client(workspace: Path, identifier: str) -> dict:
    credentials = load_credentials(workspace)
    matches = [(client_id, client) for client_id, client in credentials["tokens"].items() if client_id == identifier or client.get("name") == identifier]
    if not matches:
        raise AtomError("Client was not found", 404, "client_not_found")
    if len(matches) > 1:
        raise AtomError("More than one client uses that name. Use its client ID.", 409, "client_ambiguous")
    client_id, client = matches[0]
    del credentials["tokens"][client_id]
    save_credentials(workspace, credentials)
    return {key: value for key, value in client.items() if key != "token_hash"}


def load_state(workspace: Path) -> dict:
    initialize_workspace(workspace)
    try:
        return json.loads((workspace / "state.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"server": None, "runtime": None, "models": {}, "jobs": {}}


def save_state(workspace: Path, state: dict) -> None:
    atomic_write(workspace / "state.json", state)


def run_command(command: list[str], timeout: int = 5) -> tuple[int, str]:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)
        return result.returncode, (result.stdout or result.stderr).strip()
    except (OSError, subprocess.SubprocessError):
        return 1, ""


