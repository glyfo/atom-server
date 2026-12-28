"""Deterministic, original procedural music for remote media production."""

from __future__ import annotations

import json
import math
import random
import re
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path
from typing import Any

SYNTH_RATE = 8000
SAMPLE_RATE = 48000
TARGET_LUFS = -26.0
FADE_IN, FADE_OUT = 1.5, 2.5
CHORD_SECONDS, CROSSFADE = 8.0, 3.0
MAX_SECONDS = 600.0
PROGRESSION = (
    (110.00, 164.81, 261.63, 329.63),
    (87.31, 130.81, 220.00, 261.63),
    (130.81, 196.00, 329.63, 392.00),
    (98.00, 146.83, 246.94, 293.66),
)


class MusicError(ValueError):
    def __init__(self, message: str, status: int = 400, code: str = "skill_input_invalid") -> None:
        super().__init__(message)
        self.status, self.code = status, code


def _chord(frequencies: tuple[float, ...], rng: random.Random, count: int) -> tuple[list[float], list[float]]:
    left, right = [0.0] * count, [0.0] * count
    step = 2 * math.pi / SYNTH_RATE
    for frequency in frequencies:
        cents = (-8.0, 0.0, 7.0) if frequency > 120 else (-4.0, 4.0)
        weight = 1.0 if frequency > 120 else 0.7
        for number, offset in enumerate(cents):
            hz = frequency * 2 ** (offset / 1200)
            phase, pan = rng.uniform(0, 2 * math.pi), 0.5 + 0.3 * math.sin(number * 2.1 + frequency)
            gl, gr = weight * math.sqrt(1 - pan) / len(cents), weight * math.sqrt(pan) / len(cents)
            slow, depth = rng.uniform(0.05, 0.15) * 2 * math.pi / SYNTH_RATE, rng.uniform(0, 6.28)
            for index in range(count):
                drift = 0.0015 * math.sin(slow * index + depth)
                value = math.sin(step * hz * index + phase + drift) + 0.22 * math.sin(2 * (step * hz * index + phase + drift))
                left[index] += value * gl
                right[index] += value * gr
    return left, right


def _synthesize(seconds: float, seed: int) -> list[float]:
    rng = random.Random(seed)
    total = int(round(seconds * SYNTH_RATE))
    left, right = [0.0] * total, [0.0] * total
    window, hop = int(CHORD_SECONDS * SYNTH_RATE), int((CHORD_SECONDS - CROSSFADE) * SYNTH_RATE)
    begin, chord = -int(CROSSFADE / 2 * SYNTH_RATE), 0
    while begin < total:
        last = min(total, begin + window)
        if last > max(0, begin):
            roots = PROGRESSION[chord % len(PROGRESSION)]
            body_l, body_r = _chord(roots, rng, window)
            sub_step = 2 * math.pi * roots[0] / 2 / SYNTH_RATE
            for index in range(max(0, begin), last):
                local = index - begin
                swell = math.sin(math.pi * local / window) ** 2
                sub = 0.22 * math.sin(sub_step * local)
                left[index] += (body_l[local] + sub) * swell
                right[index] += (body_r[local] + sub) * swell
        begin += hop
        chord += 1
    peak = max(max(map(abs, left)), max(map(abs, right)), 1e-9)
    mixed: list[float] = []
    for l_value, r_value in zip(left, right, strict=True):
        mixed.extend((l_value / peak * 0.5, r_value / peak * 0.5))
    return mixed


def _run(command: list[str], *, allow_failure: bool = False) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise MusicError(f"Could not run {Path(command[0]).name}: {error}", 500, "skill_execution_failed") from error
    if result.returncode and not allow_failure:
        raise MusicError(f"{Path(command[0]).name} failed: {result.stderr.strip()[-1500:] or 'no diagnostic output'}", 500, "skill_execution_failed")
    return result


def _levels(path: Path) -> dict[str, float | None]:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise MusicError("FFmpeg is not installed on Atom Server", 503, "music_runtime_unavailable")
    result = _run([ffmpeg, "-hide_banner", "-nostats", "-i", str(path), "-vn", "-af", "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"], allow_failure=True)
    matches = re.findall(r'\{\s*"input_i".*?\}', result.stderr, flags=re.DOTALL)
    try:
        values = json.loads(matches[-1])
        def number(key: str) -> float | None:
            return float(values[key]) if values.get(key) not in (None, "-inf", "inf", "nan") else None
        return {"integrated_lufs": number("input_i"), "true_peak_dbtp": number("input_tp")}
    except (IndexError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        return {"integrated_lufs": None, "true_peak_dbtp": None}


def generate(seconds: float, seed: int = 7) -> tuple[bytes, dict[str, Any]]:
    """Generate a 48 kHz stereo PCM WAV and return remote quality measurements."""
    if not math.isfinite(seconds) or not FADE_IN + FADE_OUT + 1 <= seconds <= MAX_SECONDS:
        raise MusicError(f"seconds must be between 5 and {MAX_SECONDS:g}")
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= 2**31 - 1:
        raise MusicError("seed must be an integer from 0 through 2147483647")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise MusicError("FFmpeg is not installed on Atom Server", 503, "music_runtime_unavailable")
    samples = _synthesize(seconds, seed)
    with tempfile.TemporaryDirectory(prefix="atom-music-") as directory:
        root = Path(directory)
        raw, shaped, output = root / "pad.raw", root / "shaped.wav", root / "soundtrack.wav"
        raw.write_bytes(struct.pack(f"<{len(samples)}f", *samples))
        fade_out = seconds - FADE_OUT
        chain = (
            f"aresample={SAMPLE_RATE},lowpass=f=1500:p=2,lowpass=f=1800,highpass=f=35,"
            "aecho=0.7:0.55:67|131|229|353|521:0.32|0.26|0.2|0.15|0.1,"
            f"afade=t=in:st=0:d={FADE_IN}:curve=qsin,afade=t=out:st={fade_out:.3f}:d={FADE_OUT}:curve=qsin,"
            f"atrim=duration={seconds:.3f},apad=whole_dur={seconds:.3f}"
        )
        _run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "f32le", "-ar", str(SYNTH_RATE), "-ac", "2", "-i", str(raw), "-af", chain, "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(shaped)])
        levels = _levels(shaped)
        lufs = levels["integrated_lufs"]
        if lufs is None:
            raise MusicError("The loudness of the generated soundtrack could not be measured", 500, "skill_execution_failed")
        gain = TARGET_LUFS - lufs
        _run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(shaped), "-af", f"volume={gain:.3f}dB,alimiter=limit=0.5:level=disabled", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(output)])
        final_levels = _levels(output)
        data = output.read_bytes()
    return data, {"seconds": seconds, "sample_rate": SAMPLE_RATE, "channels": 2, "seed": seed, "target_lufs": TARGET_LUFS, **final_levels}
