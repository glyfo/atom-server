#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 GLYFO LABS LLC
"""Reusable, deterministic motion design components for Atom scene projects."""
from __future__ import annotations

import hashlib
import json
import math
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

SCHEMA = "atom.motion-plan/v1"
SKILLS = (
    "motion.typography", "motion.transition", "motion.camera", "motion.composition",
    "motion.graphics", "motion.effects", "motion.choreography", "motion.scene",
    "motion.synchronization",
)
SKILL_CONFIGS: dict[str, dict[str, Any]] = {
    "motion.typography": {"entrance": "line-reveal", "stagger_frames": 4, "emphasis": "source-led"},
    "motion.transition": {"default": "match-cut", "duration_frames": 16},
    "motion.camera": {"default": "slow-push", "intensity": 0.035, "alternate_direction": True},
    "motion.composition": {"safe_margin": 72, "text_width_ratio": 0.86, "grid": "editorial"},
    "motion.graphics": {"reveal": "draw-on", "label_anchor": "stable", "max_elements": 5, "stagger_frames": 8},
    "motion.effects": {"grain": 0.018, "vignette": 0.14, "light_sweep": False, "particles": 0},
    "motion.choreography": {"opening_hold_frames": 8, "scene_overlap_frames": 0, "closing_hold_frames": 20},
    "motion.scene": {"persistent_elements": ["atom-progress", "section-marker"], "visual_role_policy": "story-led"},
    "motion.synchronization": {"basis": "narration-cues", "caption_anchor": "lower-safe-area", "minimum_title_hold_seconds": 1.2},
}
CONFIG_RULES: dict[str, dict[str, tuple[type | tuple[type, ...], Any, Any]]] = {
    "motion.typography": {"entrance": (str, {"line-reveal", "word-stagger"}, None), "stagger_frames": (int, 0, 12), "emphasis": (str, {"none", "source-led", "underline", "highlight"}, None)},
    "motion.transition": {"default": (str, {"opening-reveal", "match-cut", "mask-reveal", "dissolve", "resolve", "cut"}, None), "duration_frames": (int, 4, 60)},
    "motion.camera": {"default": (str, {"static", "slow-push", "slow-pull", "drift"}, None), "intensity": ((int, float), 0, 0.08), "alternate_direction": (bool, None, None)},
    "motion.composition": {"safe_margin": (int, 40, 160), "text_width_ratio": ((int, float), 0.6, 0.96), "grid": (str, {"editorial", "split", "centered"}, None)},
    "motion.graphics": {"reveal": (str, {"draw-on", "fade", "none"}, None), "label_anchor": (str, {"stable", "top", "bottom"}, None), "max_elements": (int, 1, 8), "stagger_frames": (int, 0, 30)},
    "motion.effects": {"grain": ((int, float), 0, 0.04), "vignette": ((int, float), 0, 0.32), "light_sweep": (bool, None, None), "particles": (int, 0, 64)},
    "motion.choreography": {"opening_hold_frames": (int, 0, 90), "scene_overlap_frames": (int, 0, 30), "closing_hold_frames": (int, 0, 120)},
    "motion.scene": {"persistent_elements": (list, None, None), "visual_role_policy": (str, {"story-led", "data-led", "product-led"}, None)},
    "motion.synchronization": {"basis": (str, {"narration-cues", "scene-cues"}, None), "caption_anchor": (str, {"lower-safe-area", "upper-safe-area"}, None), "minimum_title_hold_seconds": ((int, float), 0.2, 4.0)},
}


class MotionDesignError(ValueError):
    """Raised when a motion plan or a motion skill request is invalid."""


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise MotionDesignError(f"Cannot read motion project file: {path}") from error
    if not isinstance(value, dict):
        raise MotionDesignError(f"Motion project file must contain an object: {path}")
    return value


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def _project(path: Path) -> tuple[Path, dict[str, Any]]:
    root = path.expanduser().resolve()
    scene_path = root / "scene.json"
    project = _read_json(scene_path)
    scenes = project.get("scenes")
    if not isinstance(scenes, list) or not scenes or not all(isinstance(scene, dict) for scene in scenes):
        raise MotionDesignError("Motion design requires a composed scene.json with at least one scene")
    fps = project.get("fps", 30)
    if not isinstance(fps, int) or isinstance(fps, bool) or not 1 <= fps <= 60:
        raise MotionDesignError("Motion project fps must be an integer from 1 through 60")
    return root, project


def _validate_config(skill: str, values: dict[str, Any]) -> None:
    rules = CONFIG_RULES[skill]
    unknown = sorted(set(values) - set(rules))
    if unknown:
        raise MotionDesignError(f"Unsupported {skill} config fields: {', '.join(unknown)}")
    for key, value in values.items():
        expected, lower, upper = rules[key]
        if not isinstance(value, expected) or isinstance(value, bool) and expected is not bool:
            raise MotionDesignError(f"{skill}.config.{key} has an invalid type")
        if isinstance(lower, set) and value not in lower:
            raise MotionDesignError(f"{skill}.config.{key} must be one of: {', '.join(sorted(lower))}")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if lower is not None and isinstance(lower, (int, float)) and value < lower or upper is not None and value > upper:
                raise MotionDesignError(f"{skill}.config.{key} is outside its supported range")
        if key == "persistent_elements" and (not value or not all(isinstance(item, str) and item.strip() for item in value) or len(set(value)) != len(value)):
            raise MotionDesignError("motion.scene.config.persistent_elements must contain unique nonempty ids")
        if key == "persistent_elements" and any(item not in {"atom-progress", "section-marker"} for item in value):
            raise MotionDesignError("motion.scene persistent element ids must be atom-progress or section-marker")


def _transition(index: int, count: int, role: str) -> str:
    if index == 0:
        return "opening-reveal"
    if index == count - 1 or role in {"conclusion", "cta"}:
        return "resolve"
    return ("match-cut", "mask-reveal", "dissolve")[index % 3]


def _scene_motion(scene: dict[str, Any], index: int, count: int, duration_frames: int) -> dict[str, Any]:
    kind = str(scene.get("kind", "content"))
    layout = str(scene.get("layout", "hero-image"))
    role = "opening" if index == 0 else "conclusion" if index == count - 1 else kind
    camera_mode = "slow-push" if scene.get("image") else "drift" if index % 2 else "static"
    direction = "left" if index % 2 else "right"
    return {
        "role": role,
        "start_frame": 0,
        "duration_frames": duration_frames,
        "camera": {"mode": camera_mode, "direction": direction, "intensity": 0.025 if camera_mode != "static" else 0.0},
        "typography": {"entrance": "line-reveal" if index in {0, count - 1} else "word-stagger", "stagger_frames": 3, "hold_min_frames": 36},
        "transition": {"kind": _transition(index, count, role), "duration_frames": 16},
        "graphics": {"mode": "draw-on" if layout in {"process-flow", "metric-highlight"} else "quiet", "label_anchor": "stable"},
        "effects": {"grain": 0.014, "vignette": 0.12 if scene.get("image") else 0.0, "light_sweep": False, "particles": 0},
        "composition": {"safe_margin": 72, "text_width_ratio": 0.86, "layout": layout},
    }


def _build_plan(project: dict[str, Any]) -> dict[str, Any]:
    fps = int(project.get("fps", 30))
    scenes = project["scenes"]
    total_frames = round(float(project.get("target_duration_seconds", 0)) * fps)
    if total_frames <= 0 or not math.isfinite(float(project.get("target_duration_seconds", 0))):
        raise MotionDesignError("Motion project needs a positive, finite target duration")
    cursor = 0
    elapsed_seconds = 0.0
    scene_tracks = []
    elements: list[dict[str, Any]] = []
    for index, scene in enumerate(scenes):
        seconds = scene.get("duration_seconds")
        if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or seconds <= 0 or not math.isfinite(seconds):
            raise MotionDesignError(f"Scene {scene.get('id', index)} has an invalid duration")
        elapsed_seconds += seconds
        # Quantize cumulative boundaries, not each floating-point duration in
        # isolation. Independent rounding can drop a frame across a multi-scene
        # timeline (for example, seven 35-second scene durations at 30 fps).
        end_frame = total_frames if index == len(scenes) - 1 else round(elapsed_seconds * fps)
        length = end_frame - cursor
        if length < 1:
            raise MotionDesignError(f"Scene {scene.get('id', index)} is shorter than one output frame")
        motion = _scene_motion(scene, index, len(scenes), length)
        motion["start_frame"] = cursor
        scene_tracks.append({"scene_id": str(scene.get("id", index)), **motion})
        scene["motion"] = motion
        scene_id = str(scene.get("id", index))
        element_end = cursor + length
        elements.append({"id": f"{scene_id}.title", "kind": "typography.title", "scene_id": scene_id, "source": "headline", "start_frame": cursor, "end_frame": element_end, "z_index": 30, "tracks": {}})
        if scene.get("image"):
            elements.append({"id": f"{scene_id}.image", "kind": "visual.image", "scene_id": scene_id, "source": "image", "start_frame": cursor, "end_frame": element_end, "z_index": 10, "tracks": {}})
        if scene.get("metric") or scene.get("diagram_steps") or scene.get("visual_mode") == "data_graphic":
            elements.append({"id": f"{scene_id}.graphic", "kind": "visual.graphic", "scene_id": scene_id, "source": "metric" if scene.get("metric") else "diagram_steps", "start_frame": cursor, "end_frame": element_end, "z_index": 20, "tracks": {}})
        if scene.get("body"):
            elements.append({"id": f"{scene_id}.body", "kind": "typography.body", "scene_id": scene_id, "source": "body", "start_frame": cursor, "end_frame": element_end, "z_index": 32, "tracks": {}})
        cursor += length
    if cursor != total_frames:
        raise MotionDesignError(f"Motion scene track spans {cursor} frames, expected {total_frames}")
    seed_material = json.dumps({"title": project.get("title"), "scenes": [s.get("id") for s in scenes]}, sort_keys=True)
    seed = hashlib.sha256(seed_material.encode("utf-8")).hexdigest()[:16]
    plan = {
        "schema": SCHEMA,
        "version": 1,
        "fps": fps,
        "duration_frames": total_frames,
        "seed": seed,
        "renderer": "hyperframes",
        "components": {},
        "elements": elements,
        "scene_tracks": scene_tracks,
        "persistent_elements": [
            {"id": "atom-progress", "kind": "progress-line", "scope": "composition", "z_index": 100, "safe_area": "bottom"},
            {"id": "section-marker", "kind": "section-marker", "scope": "scene", "z_index": 90, "safe_area": "top"},
        ],
        "quality_gates": ["frame-coverage", "scene-track-coverage", "transition-bounds", "text-safe-area", "deterministic-seed"],
        "limitations": ["Motion tracks are declarative; renderer and graphics-block support are recorded separately", "Visual relevance and narrative quality still require human review"],
    }
    return plan


def apply_skill(project_dir: Path, skill: str, *, config_path: Path | None = None, scene_id: str | None = None) -> dict[str, Any]:
    if skill not in SKILLS:
        raise MotionDesignError(f"Unknown motion design Skill '{skill}'")
    root, project = _project(project_dir)
    config = dict(SKILL_CONFIGS[skill])
    if config_path is not None:
        supplied = _read_json(config_path.expanduser().resolve())
        if supplied.get("schema") != "atom.motion-skill-config/v1":
            raise MotionDesignError("Motion config must use schema atom.motion-skill-config/v1")
        supplied_skill = supplied.get("skill")
        if supplied_skill not in {None, skill}:
            raise MotionDesignError(f"Motion config is for '{supplied_skill}', not '{skill}'")
        values = supplied.get("config", {})
        if not isinstance(values, dict):
            raise MotionDesignError("Motion config.config must be an object")
        _validate_config(skill, values)
        config.update(values)
    plan_path = root / "motion-plan.json"
    if plan_path.is_file():
        plan = _read_json(plan_path)
        if plan.get("schema") != SCHEMA:
            raise MotionDesignError(f"Motion plan must use schema {SCHEMA}")
    else:
        plan = _build_plan(project)
    selected = [row for row in plan["scene_tracks"] if scene_id is None or row["scene_id"] == scene_id]
    if not selected:
        raise MotionDesignError(f"Unknown scene id '{scene_id}'")
    plan["components"][skill] = {"version": "1.0.0", "config": config, "scene_id": scene_id, "status": "applied"}
    if skill == "motion.scene":
        plan["persistent_elements"] = [
            {"id": element_id, "kind": "progress-line" if element_id == "atom-progress" else "section-marker", "scope": "composition" if element_id == "atom-progress" else "scene", "z_index": 100 if element_id == "atom-progress" else 90, "safe_area": "bottom" if element_id == "atom-progress" else "top"}
            for element_id in config.get("persistent_elements", ["atom-progress", "section-marker"])
        ]
    for row in selected:
        motion = next((scene["motion"] for scene in project["scenes"] if str(scene.get("id")) == row["scene_id"]), None)
        if not isinstance(motion, dict):
            raise MotionDesignError(f"Scene '{row['scene_id']}' has no motion track")
        section = skill.removeprefix("motion.")
        previous = motion.get(section, {})
        motion[section] = {**(previous if isinstance(previous, dict) else {}), **config}
        if skill == "motion.transition" and isinstance(config.get("default"), str):
            motion[section]["kind"] = config["default"]
        if skill == "motion.camera" and isinstance(config.get("default"), str):
            motion[section]["mode"] = config["default"]
        if skill == "motion.choreography":
            opening_hold = int(config.get("opening_hold_frames", 0)) if row.get("role") == "opening" else 0
            closing_hold = int(config.get("closing_hold_frames", 0)) if row.get("role") == "conclusion" else 0
            reveal_allowance = min(24, max(1, int(row["duration_frames"]) // 3))
            entrance_start = opening_hold if opening_hold else max(0, int(row["duration_frames"]) - closing_hold - reveal_allowance) if closing_hold else 8
            motion["choreography"] = {
                **config,
                "scene_start_frame": row["start_frame"],
                "scene_end_frame": row["start_frame"] + row["duration_frames"],
                "entrance_start_frame": min(entrance_start, max(0, int(row["duration_frames"]) - 1)),
            }
        elif skill == "motion.synchronization":
            cue_path = root / "caption-cues.json"
            cues_value = _read_json(cue_path) if cue_path.is_file() else {"cues": []}
            cues = cues_value.get("cues", [])
            if not isinstance(cues, list):
                raise MotionDesignError("caption-cues.json must contain a cues list")
            scene_start = int(row["start_frame"])
            scene_end = scene_start + int(row["duration_frames"])
            scene_cues = []
            for cue in cues:
                if not isinstance(cue, dict):
                    continue
                try:
                    cue_start = round(float(cue["start_seconds"]) * int(plan["fps"]))
                    cue_end = round(float(cue["end_seconds"]) * int(plan["fps"]))
                except (KeyError, TypeError, ValueError) as error:
                    raise MotionDesignError("caption cue is missing valid start_seconds or end_seconds") from error
                if cue_start < scene_end and cue_end > scene_start:
                    scene_cues.append({"start_frame": max(scene_start, cue_start), "end_frame": min(scene_end, cue_end), "text": str(cue.get("text", ""))})
            title_start = max(0, scene_cues[0]["start_frame"] - scene_start) if scene_cues else 8
            motion["synchronization"] = {
                **config,
                "cue_source": "caption-cues.json",
                "narration_cues": scene_cues,
                "title_start_frame": title_start,
                "minimum_title_hold_frames": math.ceil(float(config.get("minimum_title_hold_seconds", 1.2)) * int(plan["fps"])),
            }
    for element in plan["elements"]:
        if scene_id is not None and element["scene_id"] != scene_id:
            continue
        tracks = element.setdefault("tracks", {})
        kind = str(element.get("kind", ""))
        if skill == "motion.typography" and kind.startswith("typography."):
            tracks["typography"] = dict(config)
        elif skill == "motion.camera" and kind == "visual.image":
            tracks["camera"] = dict(config)
        elif skill == "motion.composition":
            tracks["composition"] = dict(config)
        elif skill == "motion.graphics" and kind == "visual.graphic":
            tracks["graphics"] = dict(config)
        elif skill == "motion.effects" and kind == "visual.image":
            tracks["effects"] = dict(config)
        elif skill == "motion.synchronization" and kind.startswith("typography."):
            scene_motion = next((scene.get("motion", {}) for scene in project["scenes"] if str(scene.get("id")) == element["scene_id"]), {})
            tracks["synchronization"] = dict(scene_motion.get("synchronization", {})) if isinstance(scene_motion, dict) else dict(config)
        elif skill == "motion.choreography":
            tracks["choreography"] = {"start_frame": element["start_frame"], "end_frame": element["end_frame"]}
    plan["scene_tracks"] = [
        {"scene_id": str(scene.get("id")), **scene["motion"]}
        for scene in project["scenes"]
    ]
    project["motion_timeline"] = {key: plan[key] for key in ("schema", "version", "fps", "duration_frames", "seed", "scene_tracks", "elements", "persistent_elements")}
    _write_json(root / "scene.json", project)
    _write_json(plan_path, plan)
    return {"status": "succeeded", "skill": skill, "scenes": len(selected), "motion_plan": str(plan_path), "schema": SCHEMA}


def evaluate_render(project_dir: Path, video_path: Path, output_dir: Path | None = None) -> dict[str, Any]:
    root, project = _project(project_dir)
    plan = _read_json(root / "motion-plan.json")
    if plan.get("schema") != SCHEMA:
        raise MotionDesignError("Motion plan is missing or uses an unsupported schema")
    missing_skills = sorted(set(SKILLS) - set(plan.get("components", {})))
    if missing_skills:
        raise MotionDesignError(f"Motion plan is incomplete; apply all design skills before evaluation: {', '.join(missing_skills)}")
    if not isinstance(plan.get("scene_tracks"), list) or not plan["scene_tracks"]:
        raise MotionDesignError("Motion plan must include at least one scene track")
    video = video_path.expanduser().resolve()
    if not video.is_file() or video.stat().st_size < 1024:
        raise MotionDesignError(f"Rendered video is missing or empty: {video}")
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise MotionDesignError("Motion evaluation requires ffmpeg and ffprobe")
    has_3d = any(
        isinstance(scene, dict) and any(
            isinstance(block, dict) and block.get("layer") == "graphics" and block.get("id") == "root-zone-cutaway-3d"
            for block in scene.get("design_blocks", [])
        )
        for scene in project.get("scenes", [])
    )
    render_manifest_path = video.with_suffix(video.suffix + ".manifest.json")
    try:
        render_manifest = json.loads(render_manifest_path.read_text(encoding="utf-8")) if render_manifest_path.is_file() else {}
    except (OSError, json.JSONDecodeError):
        render_manifest = {}
    execution = render_manifest.get("execution", {}) if isinstance(render_manifest, dict) else {}
    execution = execution if isinstance(execution, dict) else {}
    renderer_name = str(execution.get("browser_renderer") or "")
    hardware_webgl = (
        execution.get("provider") == "remote.gpu"
        and execution.get("browser_gpu") == "hardware"
        and "NVIDIA" in renderer_name
    )
    probe = subprocess.run([ffprobe, "-v", "error", "-count_frames", "-show_streams", "-show_format", "-of", "json", str(video)], capture_output=True, text=True, check=False, timeout=120)
    if probe.returncode:
        raise MotionDesignError(f"ffprobe could not inspect rendered video: {probe.stderr[-1000:]}")
    metadata = json.loads(probe.stdout)
    stream = next((item for item in metadata.get("streams", []) if item.get("codec_type") == "video"), None)
    if not stream:
        raise MotionDesignError("Rendered file contains no video stream")
    fps = plan["fps"]
    total = plan["duration_frames"]
    if not isinstance(fps, int) or not isinstance(total, int) or fps < 1 or total < 1:
        raise MotionDesignError("Motion plan has invalid frame-rate or duration metadata")
    sample_set = {0, min(total - 1, fps // 2), total - 1}
    for track in plan["scene_tracks"]:
        start = int(track["start_frame"])
        end = start + int(track["duration_frames"])
        sample_set.update({min(total - 1, start + int(track["duration_frames"]) // 2), min(total - 1, end - 1)})
        if start > 0:
            sample_set.add(max(0, start - int(track["transition"]["duration_frames"])))
    sample_frames = sorted(sample_set)
    review_dir = (output_dir or root / "review" / "motion").expanduser().resolve()
    review_dir.mkdir(parents=True, exist_ok=True)
    frames = []
    for frame in sample_frames:
        target = review_dir / f"frame-{frame:06d}.png"
        result = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(video), "-vf", f"select=eq(n\\,{frame})", "-vsync", "0", "-frames:v", "1", "-y", str(target)], capture_output=True, text=True, check=False, timeout=60)
        if result.returncode or not target.is_file() or target.stat().st_size == 0:
            raise MotionDesignError(f"Could not sample rendered frame {frame}: {result.stderr[-500:]}")
        frames.append({"frame": frame, "seconds": round(frame / fps, 3), "path": str(target), "bytes": target.stat().st_size})
    duration = float(metadata.get("format", {}).get("duration", 0))
    try:
        frames_count = int(stream["nb_read_frames"])
    except (KeyError, TypeError, ValueError) as error:
        raise MotionDesignError("ffprobe did not return a decoded frame count") from error
    scene_coverage = sum(int(item["duration_frames"]) for item in plan["scene_tracks"])
    expected_video_fps = stream.get("avg_frame_rate") or stream.get("r_frame_rate")
    try:
        numerator, denominator = (int(part) for part in str(expected_video_fps).split("/", 1))
        actual_fps = numerator / denominator if denominator else 0
    except (TypeError, ValueError):
        actual_fps = 0
    checks = [
        {"id": "video-stream", "passed": stream.get("codec_name") == "h264" and stream.get("width") == 1080 and stream.get("height") == 1920},
        {"id": "frame-rate", "passed": math.isclose(actual_fps, fps, rel_tol=0, abs_tol=0.01), "expected": fps, "actual": actual_fps},
        {"id": "frame-coverage", "passed": frames_count == total, "expected": total, "actual": frames_count},
        {"id": "scene-track-coverage", "passed": scene_coverage == total, "expected": total, "actual": scene_coverage},
        {"id": "transition-bounds", "passed": all(0 <= int(item["transition"]["duration_frames"]) <= min(60, int(item["duration_frames"]) // 3) for item in plan["scene_tracks"])},
        {"id": "sampled-frames", "passed": len(frames) == len(sample_frames)},
    ]
    if has_3d:
        checks.append({
            "id": "three-js-hardware-webgl",
            "passed": hardware_webgl,
            "provider": execution.get("provider"),
            "browser_gpu": execution.get("browser_gpu"),
            "renderer": renderer_name or None,
        })
    columns = min(3, len(frames))
    positions = "|".join(f"{(index % columns) * 270}_{(index // columns) * 480}" for index in range(len(frames)))
    inputs: list[str] = []
    filters: list[str] = []
    for index, frame in enumerate(frames):
        inputs.extend(["-i", frame["path"]])
        filters.append(f"[{index}:v]scale=270:480:force_original_aspect_ratio=decrease,pad=270:480:(ow-iw)/2:(oh-ih)/2:black[s{index}]")
    filters.append(f"{''.join(f'[s{index}]' for index in range(len(frames)))}xstack=inputs={len(frames)}:layout={positions}:fill=black[out]")
    contact_sheet = review_dir / "contact-sheet.png"
    montage = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", *inputs, "-filter_complex", ";".join(filters), "-map", "[out]", "-frames:v", "1", "-y", str(contact_sheet)], capture_output=True, text=True, check=False, timeout=120)
    if montage.returncode or not contact_sheet.is_file() or contact_sheet.stat().st_size == 0:
        raise MotionDesignError(f"Could not build motion contact sheet: {montage.stderr[-500:]}")
    report = {
        "schema": "atom.motion-evaluation/v1", "result": "passed" if all(item["passed"] for item in checks) else "failed",
        "engine": "hyperframes",
        "backend": "remote-gpu-webgl" if hardware_webgl else "remote-or-local-cpu",
        "render_execution": {
            "provider": execution.get("provider"),
            "browser_gpu": execution.get("browser_gpu"),
            "renderer": renderer_name or None,
            "video_encoder": execution.get("video_encoder"),
            "gpu_metrics": execution.get("gpu_metrics"),
            "manifest": str(render_manifest_path) if render_manifest else None,
        },
        "video": {"path": str(video), "sha256": hashlib.sha256(video.read_bytes()).hexdigest(), "bytes": video.stat().st_size, "width": stream.get("width"), "height": stream.get("height"), "fps": fps, "frames": frames_count, "duration_seconds": round(duration, 3)},
        "motion_plan": {"path": str(root / "motion-plan.json"), "sha256": hashlib.sha256((root / "motion-plan.json").read_bytes()).hexdigest(), "skills": sorted(plan.get("components", {})), "required_skills": list(SKILLS)},
        "checks": checks, "sampled_frames": frames, "contact_sheet": str(contact_sheet),
        "human_review_required": ["title hierarchy and text bounds", "visual continuity across scene transitions", "story and image relevance", "narration and motion synchronization"],
        "limitations": [item for item in plan.get("limitations", []) if not (hardware_webgl and ("WebGL" in item or "3D" in item))], "created_unix_ms": round(time.time() * 1000),
    }
    report_path = review_dir / "motion-evaluation.json"
    _write_json(report_path, report)
    if report["result"] != "passed":
        raise MotionDesignError(f"Rendered motion evaluation failed. Review {report_path}")
    return {"status": "succeeded", "skill": "motion.evaluate", "result": report["result"], "report_file": str(report_path), "frames": len(frames), "skills": report["motion_plan"]["skills"]}
