"""Isolated CPU worker for local narration and speech recognition."""
from __future__ import annotations

import argparse
import difflib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path


def _tts_pipeline(models: Path, voice: str):
    import soundfile as sf
    import torch
    from kokoro import KModel, KPipeline

    manifest = json.loads(Path(__file__).with_name("voice-models.json").read_text(encoding="utf-8"))
    tts = manifest["models"]["tts"]
    voice_info = next((item for item in tts["voices"].values() if item["id"] == voice), None)
    if voice_info is None:
        raise ValueError("Unknown voice. Choose af_heart, ef_dora, or em_alex.")
    model_dir = models / "tts"
    model = KModel(repo_id=tts["id"], config=str(model_dir / "config.json"), model=str(model_dir / "kokoro-v1_0.pth")).to("cpu").eval()
    pipeline = KPipeline(lang_code=voice_info["language"], repo_id=tts["id"], model=model)
    if voice_info["language"] == "a":
        pipeline.g2p.lexicon.golds["atom"] = "ˈætəm"
    return pipeline, voice_info, torch, sf


def _speak(pipeline, torch, sf, text: str, output: Path, voice_path: Path, rate: int) -> None:
    chunks = []
    with torch.inference_mode():
        for _, _, audio in pipeline(text, voice=str(voice_path), speed=rate / 180.0):
            if audio is not None and len(audio):
                chunks.append(audio.detach().cpu())
    if not chunks:
        raise ValueError("Kokoro returned no speech audio")
    waveform = torch.cat(chunks).numpy()
    output.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(output), waveform, 24000, subtype="PCM_16")


def generate(models: Path, text: str, output: Path, voice: str, rate: int) -> dict[str, object]:
    import soundfile as sf
    import torch
    pipeline, _voice_info, _torch, _sf = _tts_pipeline(models, voice)
    model_dir = models / "tts"
    _speak(pipeline, torch, sf, text, output, model_dir / "voices" / f"{voice}.pt", rate)
    return {"status": "succeeded", "skill": "voice-generate", "output": str(output), "backend": "Kokoro-82M", "voice": voice, "sample_rate_hz": 24000}


def transcribe(models: Path, source: Path, language: str | None) -> dict[str, object]:
    from faster_whisper import WhisperModel

    model_path = models / "transcription"
    model = WhisperModel(str(model_path), device="cpu", compute_type="int8", cpu_threads=4)
    segments, info = model.transcribe(str(source), language=language, vad_filter=True, beam_size=5, word_timestamps=True)
    values = [{"start": float(segment.start), "end": float(segment.end), "text": segment.text.strip(),
               "words": [{"word": word.word.strip(), "start": float(word.start), "end": float(word.end)} for word in (segment.words or []) if word.word.strip()]}
              for segment in segments if segment.text.strip()]
    if not values:
        raise ValueError("No speech was detected in the audio")
    return {"status": "succeeded", "skill": "audio-transcribe", "language": info.language, "language_probability": float(info.language_probability), "segments": values}


def _normalized_words(text: str) -> list[str]:
    return [re.sub(r"[^0-9a-z]", "", word.lower()) for word in text.split()]


def _heard(segments: list[dict]) -> list[dict]:
    words = []
    for segment in segments:
        if segment.get("words"):
            words.extend({"word": item["word"], "start": item["start"], "end": item["end"]} for item in segment["words"])
            continue
        parts = str(segment.get("text", "")).split()
        if not parts:
            continue
        start, end = float(segment["start"]), float(segment["end"])
        step = (end - start) / len(parts)
        words.extend({"word": word, "start": start + index * step, "end": start + (index + 1) * step} for index, word in enumerate(parts))
    return words


def _acronyms_not_heard(text: str, segments: list[dict]) -> list[str]:
    expected = text.split()
    heard = _heard(segments)
    matcher = difflib.SequenceMatcher(None, _normalized_words(text), _normalized_words(" ".join(item["word"] for item in heard)), autojunk=False)
    unmatched = []
    for tag, first, last, _, _ in matcher.get_opcodes():
        if tag in ("replace", "delete"):
            unmatched.extend(expected[first:last])
    values = []
    for word in unmatched:
        bare = word.strip(".,;:!?\"'()“”’")
        if re.fullmatch(r"[A-Z][A-Z0-9]{2,}", bare) and bare not in values:
            values.append(bare)
    return values


def _respelled(text: str, words: list[str], mode: str) -> str:
    for word in words:
        replacement = word.capitalize() if mode == "word" else " ".join(word)
        text = re.sub(rf"(?<![A-Za-z0-9]){re.escape(word)}(?![A-Za-z0-9])", replacement, text)
    return text


def _wav_seconds(path: Path) -> float:
    import wave
    with wave.open(str(path), "rb") as audio:
        return audio.getnframes() / audio.getframerate()


def narrate(models: Path, text: str, output: Path, language: str, pace: int, target_seconds: float) -> dict[str, object]:
    import soundfile as sf
    import torch
    from faster_whisper import WhisperModel

    if language not in ("en", "es") or not 80 <= pace <= 300 or target_seconds <= 0:
        raise ValueError("Voice language, pace, or target duration is invalid")
    text = " ".join(text.split())
    if not text:
        raise ValueError("Narration text is empty")
    manifest = json.loads(Path(__file__).with_name("voice-models.json").read_text(encoding="utf-8"))
    voice = manifest["models"]["tts"]["voices"]["en" if language == "en" else "es"]["id"]
    pipeline, _voice_info, _torch, _sf = _tts_pipeline(models, voice)
    model_dir = models / "tts"
    output.parent.mkdir(parents=True, exist_ok=True)
    source = output.with_name(output.stem + ".24k.wav")
    rate = pace
    _speak(pipeline, torch, sf, text, source, model_dir / "voices" / f"{voice}.pt", rate)
    seconds = _wav_seconds(source)
    words = len(text.split())
    spoken = words / seconds * 60 if seconds > 0 else 0
    if spoken and abs(spoken - pace) / pace > 0.04:
        rate = max(80, min(300, round(rate * pace / spoken)))
        _speak(pipeline, torch, sf, text, source, model_dir / "voices" / f"{voice}.pt", rate)

    asr = WhisperModel(str(models / "transcription"), device="cpu", compute_type="int8", cpu_threads=4)

    def listen() -> list[dict]:
        segments, _info = asr.transcribe(str(source), vad_filter=True, beam_size=5, word_timestamps=True)
        result = [{"start": float(segment.start), "end": float(segment.end), "text": segment.text.strip(), "words": [{"word": item.word.strip(), "start": float(item.start), "end": float(item.end)} for item in (segment.words or []) if item.word.strip()]} for segment in segments if segment.text.strip()]
        if not result:
            raise ValueError("Whisper detected no speech in generated narration")
        return result

    best_segments = listen()
    before = len(_acronyms_not_heard(text, best_segments))
    selected_text, selected_segments, respelled = text, best_segments, None
    spoken_text = text
    if before:
        for mode in ("word", "letters"):
            pending = _acronyms_not_heard(text, selected_segments)
            if not pending:
                break
            candidate = _respelled(text, pending, mode)
            _speak(pipeline, torch, sf, candidate, source, model_dir / "voices" / f"{voice}.pt", rate)
            spoken_text = candidate
            observed = listen()
            if len(_acronyms_not_heard(text, observed)) < len(_acronyms_not_heard(text, selected_segments)):
                selected_text, selected_segments, respelled = candidate, observed, mode
                if not _acronyms_not_heard(text, observed):
                    break
    if spoken_text != selected_text:
        _speak(pipeline, torch, sf, selected_text, source, model_dir / "voices" / f"{voice}.pt", rate)
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    completed = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(source), "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le", str(output)], capture_output=True, text=True, check=False, timeout=180)
    source.unlink(missing_ok=True)
    if completed.returncode:
        raise ValueError(f"FFmpeg could not format narration WAV: {completed.stderr.strip()[-1000:]}")
    duration = _wav_seconds(output)
    return {"status": "succeeded", "voice": voice, "language": language, "rate_wpm": rate, "duration_seconds": duration, "pronunciation": {"suspects_before": before, "respelled": respelled, "still_unheard": _acronyms_not_heard(text, selected_segments)}, "sample_rate_hz": 48000}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("generate", "transcribe", "narrate"))
    parser.add_argument("--models", type=Path, required=True)
    args = parser.parse_args()
    request = json.load(sys.stdin)
    if args.action == "generate":
        result = generate(args.models, str(request["text"]), Path(request["output"]), str(request["voice"]), int(request["rate"]))
    elif args.action == "transcribe":
        result = transcribe(args.models, Path(request["input"]), request.get("language"))
    else:
        result = narrate(args.models, str(request["text"]), Path(request["output"]), str(request["language"]), int(request["pace"]), float(request["target_seconds"]))
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(f"voice worker: {error}", file=sys.stderr)
        raise SystemExit(1) from None
