#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 GLYFO LABS LLC
"""CPU-only narration and user-supplied music mixing for rendered video."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

SUPPORTED_AUDIO = {".wav", ".mp3", ".m4a"}


class MediaAudioError(ValueError):
    pass


def _run(command: list[str], *, allow_failure: bool = False, timeout: int = 600) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise MediaAudioError(f"Could not run {Path(command[0]).name}: {error}") from error
    if result.returncode and not allow_failure:
        raise MediaAudioError(f"{Path(command[0]).name} failed: {result.stderr.strip()[-2000:] or 'no diagnostic output'}")
    return result


def _probe(path: Path) -> dict[str, Any]:
    result = _run([shutil.which("ffprobe") or "ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)])
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise MediaAudioError(f"ffprobe returned invalid metadata for {path}") from error


def _duration(metadata: dict[str, Any]) -> float:
    try:
        value = float(metadata["format"]["duration"])
    except (KeyError, TypeError, ValueError) as error:
        raise MediaAudioError("Media duration is missing or invalid") from error
    if not math.isfinite(value) or value <= 0:
        raise MediaAudioError("Media duration is missing or invalid")
    return value


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def inspect_audio_file(path: Path) -> dict[str, Any]:
    path = path.expanduser().resolve()
    if path.suffix.lower() not in SUPPORTED_AUDIO:
        raise MediaAudioError("Audio must be WAV, MP3, or M4A")
    if not path.is_file() or path.stat().st_size == 0:
        raise MediaAudioError(f"Audio file is missing or empty: {path}")
    metadata = _probe(path)
    stream = next((item for item in metadata.get("streams", []) if item.get("codec_type") == "audio"), None)
    if not stream:
        raise MediaAudioError(f"No audio stream found in {path}")
    return {"path": str(path), "codec": stream.get("codec_name"), "duration_seconds": round(_duration(metadata), 3), "sample_rate": int(stream.get("sample_rate", 0) or 0), "channels": int(stream.get("channels", 0) or 0), "bytes": path.stat().st_size, "sha256": _sha256(path)}


def _loudness(path: Path) -> dict[str, float | str | None]:
    result = _run([shutil.which("ffmpeg") or "ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-vn", "-af", "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"], allow_failure=True)
    matches = re.findall(r"\{\s*\"input_i\".*?\}", result.stderr, flags=re.DOTALL)
    if not matches:
        return {"integrated_lufs": None, "true_peak_dbtp": None, "loudness_range_lu": None, "measurement": "unavailable"}
    try:
        values = json.loads(matches[-1])
        def number(key: str) -> float | None:
            return float(values[key]) if values.get(key) not in (None, "-inf", "inf", "nan") else None
        return {"integrated_lufs": number("input_i"), "true_peak_dbtp": number("input_tp"), "loudness_range_lu": number("input_lra"), "measurement": "ebur128-analysis; no loudness target applied"}
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return {"integrated_lufs": None, "true_peak_dbtp": None, "loudness_range_lu": None, "measurement": "unavailable"}


TARGET_LUFS = -16.0  # what LinkedIn, Instagram and YouTube play at without turning the video down or up
TRUE_PEAK_LIMIT_DBTP = -1.5


def _loudnorm_measure(path: Path) -> dict[str, float] | None:
    """The numbers that a second loudnorm pass needs, from a first pass that only measures."""
    result = _run([shutil.which("ffmpeg") or "ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-vn", "-af", f"loudnorm=I={TARGET_LUFS}:TP={TRUE_PEAK_LIMIT_DBTP}:LRA=11:print_format=json", "-f", "null", "-"], allow_failure=True)
    matches = re.findall(r"\{\s*\"input_i\".*?\}", result.stderr, flags=re.DOTALL)
    try:
        values = json.loads(matches[-1])
        return {key: float(values[key]) for key in ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")}
    except (IndexError, KeyError, ValueError, TypeError):
        return None


def normalize_loudness(source: Path, target: Path, target_lufs: float = TARGET_LUFS) -> dict[str, Any]:
    """Bring the sound of `source` to `target_lufs` and write the video to `target` with the picture untouched. Two passes: measure, then correct with what was measured."""
    measured = _loudnorm_measure(source)
    if measured is None:
        raise MediaAudioError("The loudness of the mix could not be measured")
    audio_filter = (f"loudnorm=I={target_lufs}:TP={TRUE_PEAK_LIMIT_DBTP}:LRA=11:measured_I={measured['input_i']}:measured_TP={measured['input_tp']}:measured_LRA={measured['input_lra']}"
                    f":measured_thresh={measured['input_thresh']}:offset={measured['target_offset']}:linear=true")
    _run([shutil.which("ffmpeg") or "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(source), "-map", "0:v:0", "-map", "0:a:0", "-c:v", "copy", "-af", audio_filter,
          "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart", str(target)], timeout=600)
    return {"target_lufs": target_lufs, "measured_before": measured}


def mix_audio(video: Path, voice: Path, output: Path, *, music: Path | None = None, duration_policy: str = "strict", music_gain: float = 0.16, target_lufs: float | None = TARGET_LUFS) -> dict[str, Any]:
    if duration_policy not in ("strict", "fit"):
        raise MediaAudioError("duration_policy must be strict or fit")
    if not math.isfinite(music_gain) or not 0 <= music_gain <= 0.5:
        raise MediaAudioError("music_gain must be from 0 through 0.5")
    video = video.expanduser().resolve(); voice = voice.expanduser().resolve(); output = output.expanduser().resolve()
    if video == output or voice == output or (music and music.expanduser().resolve() == output):
        raise MediaAudioError("Output must be a separate file from every input")
    if output.suffix.lower() != ".mp4":
        raise MediaAudioError("Mixed output must use the .mp4 extension")
    if not video.is_file() or video.stat().st_size == 0:
        raise MediaAudioError(f"Video file is missing or empty: {video}")
    if voice.suffix.lower() not in SUPPORTED_AUDIO:
        raise MediaAudioError("Voiceover must be WAV, MP3, or M4A")
    video_meta, voice_info = _probe(video), inspect_audio_file(voice)
    video_stream = next((item for item in video_meta.get("streams", []) if item.get("codec_type") == "video"), None)
    if not video_stream:
        raise MediaAudioError("Input video has no video stream")
    duration, voice_duration = _duration(video_meta), float(voice_info["duration_seconds"])
    music_info = inspect_audio_file(music) if music else None
    if music_info and duration_policy == "strict" and abs(float(music_info["duration_seconds"]) - duration) > 0.5:
        # Music is looped/trimmed, so its duration is informative rather than blocking.
        pass
    difference = voice_duration - duration
    if duration_policy == "strict" and abs(difference) > 0.5:
        raise MediaAudioError(f"Voiceover duration ({voice_duration:.2f}s) differs from video ({duration:.2f}s). Use --duration-policy fit to explicitly trim or pad it.")
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{output.stem}-", suffix=".mp4", dir=output.parent)
    os.close(fd)
    temporary = Path(temp_name)
    started = time.monotonic()
    try:
        command = [shutil.which("ffmpeg") or "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(video), "-i", str(voice)]
        if music:
            command.extend(["-stream_loop", "-1", "-i", str(music.expanduser().resolve())])
        fade_out = max(0.0, duration - 0.65)
        voice_filter = f"[1:a]volume=1,apad,atrim=duration={duration:.6f},afade=t=in:st=0:d=0.25,afade=t=out:st={fade_out:.6f}:d=0.6[voice]"
        if music:
            graph = voice_filter + f";[2:a]volume={music_gain:.4f},atrim=duration={duration:.6f},afade=t=in:st=0:d=0.6,afade=t=out:st={fade_out:.6f}:d=0.6[music];[voice][music]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0,alimiter=limit=0.95[aout]"
        else:
            graph = voice_filter + ";[voice]alimiter=limit=0.95[aout]"
        command.extend(["-filter_complex", graph, "-map", "0:v:0", "-map", "[aout]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-t", f"{duration:.6f}", "-movflags", "+faststart", str(temporary)])
        _run(command, timeout=max(300, int(duration * 10)))
        metadata = _probe(temporary)
        final_video = next((item for item in metadata.get("streams", []) if item.get("codec_type") == "video"), None)
        final_audio = next((item for item in metadata.get("streams", []) if item.get("codec_type") == "audio"), None)
        final_duration = _duration(metadata)
        if not final_video or not final_audio or final_video.get("codec_name") != video_stream.get("codec_name") or final_video.get("width") != video_stream.get("width") or final_video.get("height") != video_stream.get("height") or abs(final_duration - duration) > 0.1:
            raise MediaAudioError("Mixed file failed stream, dimension, or duration validation")
        decode = _run([shutil.which("ffmpeg") or "ffmpeg", "-v", "error", "-i", str(temporary), "-f", "null", "-"], allow_failure=True)
        if decode.returncode:
            raise MediaAudioError("Mixed MP4 failed a full audio/video decode")
        before = _loudness(temporary)
        normalization: dict[str, Any] | None = None
        if target_lufs is not None and before.get("integrated_lufs") is not None and abs(float(before["integrated_lufs"]) - target_lufs) > 0.5:  # type: ignore[arg-type]
            normalized = temporary.with_name(temporary.stem + "-normalized.mp4")
            try:
                normalization = normalize_loudness(temporary, normalized, target_lufs)
                if _run([shutil.which("ffmpeg") or "ffmpeg", "-v", "error", "-i", str(normalized), "-f", "null", "-"], allow_failure=True).returncode:
                    raise MediaAudioError("The normalized MP4 failed a full audio/video decode")
                os.replace(normalized, temporary)
            finally:
                normalized.unlink(missing_ok=True)
        levels = _loudness(temporary)
        os.replace(temporary, output)
        return {"status": "succeeded", "skill": "audio-mix", "path": str(output), "bytes": output.stat().st_size, "sha256": _sha256(output), "video": {"codec": final_video.get("codec_name"), "width": final_video.get("width"), "height": final_video.get("height"), "duration_seconds": round(final_duration, 3)}, "audio": {"codec": final_audio.get("codec_name"), "sample_rate": int(final_audio.get("sample_rate", 0) or 0), "channels": int(final_audio.get("channels", 0) or 0), "voice": voice_info, "music": music_info, "music_gain": music_gain if music else None, "duration_policy": duration_policy, "measured_levels": levels, "loudness_before": before, "normalization": normalization}, "elapsed_ms": round((time.monotonic() - started) * 1000)}
    finally:
        temporary.unlink(missing_ok=True)
