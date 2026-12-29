"""Pinned, isolated Kokoro and faster-whisper runtime for Windows media Skills."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import config as _config

VOICE_RUNTIME_VERSION = "kokoro-0.9.4-whisper-1.2.1"
VOICE_MANIFEST = Path(__file__).with_name("voice-models.json")
VOICE_REQUIREMENTS = Path(__file__).with_name("voice-requirements.txt")
VOICE_WORKER = Path(__file__).with_name("voice-worker.py")
VOICE_DOWNLOADER = Path(__file__).with_name("voice-download-models.py")
VOICE_CPU_INDEX = "https://download.pytorch.org/whl/cpu"
MINIMUM_FREE_BYTES = 4 * 1024**3
EXPECTED_PACKAGES = {"torch": "2.2.2+cpu", "kokoro": "0.9.4", "faster-whisper": "1.2.1", "av": "17.1.0", "transformers": "4.50.3", "soundfile": "0.13.1", "huggingface-hub": "0.30.2"}


class VoiceRuntimeError(RuntimeError):
    pass


def _normal(word: str) -> str:
    return re.sub(r"[^0-9a-z]", "", word.lower())


def align_transcript(script: str, segments: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    heard: list[dict[str, Any]] = []
    for segment in segments:
        words = segment.get("words")
        if words:
            heard.extend({"word": str(item["word"]).strip(), "start": float(item["start"]), "end": float(item["end"])} for item in words if str(item.get("word", "")).strip())
            continue
        parts = str(segment.get("text", "")).split()
        if parts:
            start, end = float(segment["start"]), float(segment["end"])
            step = (end - start) / len(parts)
            heard.extend({"word": word, "start": start + index * step, "end": start + (index + 1) * step} for index, word in enumerate(parts))
    words = script.split()
    if not words or not heard:
        return [], {"matched": 0, "total": len(words), "unmatched": []}
    matcher = difflib.SequenceMatcher(None, [_normal(word) for word in words], [_normal(item["word"]) for item in heard], autojunk=False)
    timed: list[dict[str, Any] | None] = [None] * len(words)
    unmatched: list[dict[str, Any]] = []
    matched = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for offset in range(i2 - i1):
                timed[i1 + offset] = {"word": words[i1 + offset], "start": heard[j1 + offset]["start"], "end": heard[j1 + offset]["end"]}
            matched += i2 - i1
        elif tag == "replace" and j2 > j1:
            start, end = heard[j1]["start"], heard[j2 - 1]["end"]
            weights = [max(1, len(_normal(word))) for word in words[i1:i2]]
            cursor = start
            for offset, weight in enumerate(weights):
                span = (end - start) * weight / sum(weights)
                timed[i1 + offset] = {"word": words[i1 + offset], "start": cursor, "end": cursor + span}
                cursor += span
            unmatched.append({"script": " ".join(words[i1:i2]), "heard": " ".join(item["word"] for item in heard[j1:j2]), "at": round(start, 2)})
    for index, item in enumerate(timed):
        if item is not None:
            continue
        before = next((timed[k] for k in range(index - 1, -1, -1) if timed[k] is not None), None)
        gap_end = next((timed[k]["start"] for k in range(index + 1, len(words)) if timed[k] is not None), None)
        start = before["end"] if before else heard[0]["start"]
        end = gap_end if gap_end is not None else max(start, heard[-1]["end"])
        run = [k for k in range(index, len(words)) if timed[k] is None]
        slot = (end - start) / len(run) if run else 0
        position = run.index(index)
        timed[index] = {"word": words[index], "start": start + position * slot, "end": start + (position + 1) * slot}
        unmatched.append({"script": words[index], "heard": "", "at": round(start, 2)})
    return [item for item in timed if item is not None], {"matched": matched, "total": len(words), "unmatched": unmatched}


def _caption_cues(timed: list[dict[str, Any]], total_seconds: float) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []

    def close() -> None:
        if current:
            found.append({"start": current[0]["start"], "end": current[-1]["end"], "text": " ".join(item["word"] for item in current)})
            current.clear()

    for item in timed:
        current.append(item)
        sentence_end = item["word"].rstrip("\"')”’").endswith((".", "?", "!"))
        comma = item["word"].endswith((",", ";", ":")) and len(current) >= 4
        if sentence_end or comma or len(current) >= 7 or current[-1]["end"] - current[0]["start"] >= 3.4:
            close()
    close()
    merged: list[dict[str, Any]] = []
    for cue in found:
        if merged and len(cue["text"].split()) <= 2 and not merged[-1]["text"].rstrip().endswith((".", "?", "!")) and len(merged[-1]["text"].split()) + len(cue["text"].split()) <= 10 and cue["end"] - merged[-1]["start"] <= 4.4:
            merged[-1] = {"start": merged[-1]["start"], "end": cue["end"], "text": merged[-1]["text"] + " " + cue["text"]}
        else:
            merged.append(cue)
    previous_end = 0.0
    for cue in merged:
        cue["start"] = max(cue["start"], previous_end)
        cue["end"] = min(total_seconds, max(cue["end"], cue["start"] + 0.2))
        previous_end = cue["end"]
    return merged


def transcript_srt(script: str, segments: list[dict[str, Any]], total_seconds: float) -> tuple[str, dict[str, Any]]:
    timed, report = align_transcript(script, segments)
    if not timed:
        return "", report
    cues = _caption_cues(timed, total_seconds)

    def stamp(seconds: float) -> str:
        total_ms = round(seconds * 1000)
        hours, rest = divmod(total_ms, 3_600_000)
        minutes, rest = divmod(rest, 60_000)
        secs, milliseconds = divmod(rest, 1000)
        return f"{hours:02}:{minutes:02}:{secs:02},{milliseconds:03}"

    subtitle = "\n\n".join(f"{index}\n{stamp(float(cue['start']))} --> {stamp(float(cue['end']))}\n{cue['text']}" for index, cue in enumerate(cues, 1)) + "\n"
    return subtitle, report


def _run(command: list[str], *, timeout: int, env: dict[str, str] | None = None, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(command, input=input_text, capture_output=True, text=True, check=False, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise VoiceRuntimeError(f"Could not run {Path(command[0]).name}: {error}") from error
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or "no diagnostic output"
        raise VoiceRuntimeError(f"{Path(command[0]).name} failed: {detail[-3000:]}")
    return result


def _hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class VoiceRuntimeManager:
    def __init__(self, workspace: Path):
        self.workspace = workspace
        self.root = workspace / "runtimes" / VOICE_RUNTIME_VERSION
        self.models = workspace / "models" / "voice"
        self.python = self.root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        self.report_path = self.root / "install-report.json"
        self._integrity_signature: tuple[tuple[str, int, int], ...] | None = None
        self._integrity_verified = False

    def _python_candidates(self) -> list[list[str]]:
        candidates: list[list[str]] = []
        py = shutil.which("py")
        if py:
            candidates.extend([[py, f"-3.{minor}"] for minor in (12, 11, 10)])
        candidates.append([sys.executable])
        compatible: list[list[str]] = []
        for candidate in candidates:
            try:
                result = subprocess.run(candidate + ["-c", "import sys; print('%d.%d' % sys.version_info[:2])"], capture_output=True, text=True, check=False, timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                continue
            if result.returncode == 0 and result.stdout.strip() in {"3.10", "3.11", "3.12"}:
                compatible.append(candidate)
        return compatible

    def _paths_ready(self) -> tuple[bool, dict[str, str]]:
        try:
            manifest = json.loads(VOICE_MANIFEST.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False, {}
        try:
            report = json.loads(self.report_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            report = {}
        if not isinstance(report, dict):
            report = {}
        files: dict[str, str] = {}
        if not isinstance(report, dict):
            return False, {}
        sizes: dict[str, int] = {}
        signatures: list[tuple[str, int, int]] = []
        for model_name, definition in manifest.get("models", {}).items():
            for relative in definition.get("files", []):
                path = self.models / model_name / relative
                if not path.is_file() or path.stat().st_size == 0:
                    return False, {}
                files[f"{model_name}/{relative}"] = str(path.stat().st_size)
                sizes[f"{model_name}/{relative}"] = path.stat().st_size
                signatures.append((f"{model_name}/{relative}", path.stat().st_size, path.stat().st_mtime_ns))
        expected_files = report.get("files")
        packages = report.get("packages")
        ready = report.get("schema") == "atom.voice-runtime/v1" and report.get("version") == VOICE_RUNTIME_VERSION and report.get("ready") is True
        ready = ready and self.python.is_file() and bool(files) and expected_files == sizes and packages == EXPECTED_PACKAGES
        signature = tuple(sorted(signatures))
        if ready and signature != self._integrity_signature:
            hashes = report.get("sha256")
            if not isinstance(hashes, dict):
                ready = False
            else:
                for relative in sorted(files):
                    path = self.models / relative.split("/", 1)[0] / relative.split("/", 1)[1]
                    if hashes.get(relative) != _hash(path):
                        ready = False
                        break
            self._integrity_signature, self._integrity_verified = signature, ready
        elif ready:
            ready = self._integrity_verified
        return bool(ready), files

    def status(self) -> dict[str, Any]:
        ready, files = self._paths_ready()
        try:
            report = json.loads(self.report_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            report = {}
        detail = None if ready else str(report.get("detail") or "Pinned Kokoro and Whisper runtime/models are not installed. Run atom start to prepare all media capabilities.")
        return {"status": "ready" if ready else "blocked", "ready": ready, "runtime": VOICE_RUNTIME_VERSION, "execution": "windows-cpu", "models": report.get("models", {}), "packages": report.get("packages", {}), "model_files": files, "detail": detail}

    def install(self) -> dict[str, Any]:
        ready, _files = self._paths_ready()
        if ready:
            return self.status()
        usage = shutil.disk_usage(self.workspace)
        if usage.free < MINIMUM_FREE_BYTES:
            raise VoiceRuntimeError(f"Voice runtime needs at least {MINIMUM_FREE_BYTES // 1024**3} GiB free on the Atom drive; {usage.free // 1024**3} GiB is available")
        candidates = self._python_candidates()
        if not candidates:
            raise VoiceRuntimeError("Kokoro and faster-whisper require Python 3.10, 3.11, or 3.12 on the Windows node")
        self.root.mkdir(parents=True, exist_ok=True)
        self.models.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
        env["HF_HOME"] = str(self.workspace / "cache" / "huggingface")
        env["PIP_CACHE_DIR"] = str(self.workspace / "cache" / "pip")
        Path(env["HF_HOME"]).mkdir(parents=True, exist_ok=True)
        Path(env["PIP_CACHE_DIR"]).mkdir(parents=True, exist_ok=True)
        if not self.python.is_file():
            command = candidates[0] + ["-m", "venv", str(self.root)]
            _config.log_event("preparing isolated voice runtime", runtime=VOICE_RUNTIME_VERSION)
            _run(command, timeout=180, env=env)
        if not self.python.is_file():
            raise VoiceRuntimeError("The isolated voice Python environment was not created")
        pip = [str(self.python), "-m", "pip", "install", "--disable-pip-version-check", "--only-binary=:all:"]
        _config.log_event("installing CPU-only PyTorch for voice", version="2.2.2+cpu")
        _run(pip + ["torch==2.2.2", "--index-url", VOICE_CPU_INDEX], timeout=3600, env=env)
        _config.log_event("installing pinned Kokoro and Whisper packages", runtime=VOICE_RUNTIME_VERSION)
        _run(pip + ["-r", str(VOICE_REQUIREMENTS)], timeout=3600, env=env)
        _config.log_event("downloading pinned Kokoro and Whisper model revisions")
        _run([str(self.python), str(VOICE_DOWNLOADER), str(VOICE_MANIFEST), str(self.models)], timeout=7200, env=env)
        _runtime_ready, files = self._paths_ready()
        manifest = json.loads(VOICE_MANIFEST.read_text(encoding="utf-8"))
        required = {f"{model}/{relative}" for model, definition in manifest["models"].items() for relative in definition["files"]}
        if not required.issubset(files):
            missing = sorted(required - set(files))
            raise VoiceRuntimeError("Voice model download is incomplete: " + ", ".join(missing))
        package_code = "import importlib.metadata as m,json; print(json.dumps({n:m.version(n) for n in ['torch','kokoro','faster-whisper','av','transformers','soundfile','huggingface-hub']}))"
        package_result = _run([str(self.python), "-c", package_code], timeout=60, env=env)
        packages = json.loads(package_result.stdout)
        if packages != EXPECTED_PACKAGES:
            raise VoiceRuntimeError(f"Voice package verification failed: expected {EXPECTED_PACKAGES}, found {packages}")
        hashes = {relative: _hash(self.models / relative.split("/", 1)[0] / relative.split("/", 1)[1]) for relative in sorted(required)}
        sizes = {relative: int((self.models / relative.split("/", 1)[0] / relative.split("/", 1)[1]).stat().st_size) for relative in sorted(required)}
        record = {"schema": "atom.voice-runtime/v1", "version": VOICE_RUNTIME_VERSION, "ready": True, "models": {name: {"id": definition["id"], "revision": definition["revision"], "license": definition["license"]} for name, definition in manifest["models"].items()}, "packages": packages, "sha256": hashes, "files": sizes, "completed_at": int(time.time())}
        temporary = self.report_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        temporary.replace(self.report_path)
        _config.log_event("pinned voice runtime ready", models=len(record["models"]), files=len(hashes))
        return self.status()

    def run(self, action: str, request: dict[str, Any], *, timeout: int = 1800) -> dict[str, Any]:
        status = self.status()
        if not status["ready"]:
            raise VoiceRuntimeError(str(status["detail"]))
        completed = _run([str(self.python), str(VOICE_WORKER), action, "--models", str(self.models)], timeout=timeout, input_text=json.dumps(request, ensure_ascii=False))
        try:
            result = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            raise VoiceRuntimeError("The Windows voice worker returned invalid JSON") from error
        if not isinstance(result, dict):
            raise VoiceRuntimeError("The Windows voice worker returned an invalid result")
        return result
