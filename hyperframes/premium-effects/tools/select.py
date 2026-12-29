#!/usr/bin/env python3
"""Deterministic, allow-listed effect selection."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path

ROLE_FALLBACKS = {"hook": "kinetic-headline", "proof": "metric-grid", "process": "flow-rail", "image": "parallax-photo", "cta": "cinematic-zoom"}
TRANSITIONS = {"hook": "light-leak", "proof": "whip-pan", "process": "whip-pan", "image": "parallax-photo", "cta": "cinematic-zoom"}

def select_effects(scene: dict, theme: dict | None = None, project_id: str = "default") -> dict:
    scene_id = str(scene.get("id", ""))
    role = str(scene.get("role", ""))
    if not scene_id or role not in ROLE_FALLBACKS:
        raise ValueError("scene requires a non-empty id and a supported role")
    seed = hashlib.sha256(f"{project_id}:{scene_id}".encode()).hexdigest()
    effect = ROLE_FALLBACKS[role]
    plan = {"scene_id": scene_id, "effects": [effect], "transition_out": TRANSITIONS[role], "fallback": [], "seed": seed, "theme": (theme or {}).get("id", "editorial-premium")}
    if plan["transition_out"] == effect:  # assemble.py rejects one effect applied twice
        del plan["transition_out"]
    composition_id = scene.get("composition_id")
    if composition_id is not None:
        if not isinstance(composition_id, str) or not composition_id:
            raise ValueError("scene composition_id must be a non-empty string when present")
        plan["composition_id"] = composition_id
    return plan

def select_project(scenes: list[dict], theme: dict | None = None, project_id: str = "default", catalog_path: Path | None = None) -> list[dict]:
    """Select effects in scene order while honoring each catalog video cap."""
    if not isinstance(scenes, list) or not scenes:
        raise ValueError("project scenes must be a non-empty list")
    if catalog_path is None:
        catalog_path = Path(__file__).resolve().parents[1] / "catalog.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    entries = {entry["id"]: entry for entry in catalog.get("effects", [])}
    counts: dict[str, int] = {}
    plans = []

    def choose(preferred: str, layer: str, role: str) -> str | None:
        entry = entries.get(preferred, {})
        candidates = [preferred]
        fallback = entry.get("fallback")
        if isinstance(fallback, str) and fallback not in candidates:
            candidates.append(fallback)
        candidates.extend(
            effect_id for effect_id, candidate in entries.items()
            if candidate.get("layer") == layer and role in candidate.get("roles", []) and effect_id not in candidates
        )
        for effect_id in candidates:
            candidate = entries.get(effect_id)
            if not candidate or candidate.get("layer") != layer:
                continue
            limit = candidate.get("max_per_video")
            if isinstance(limit, int) and counts.get(effect_id, 0) < limit:
                counts[effect_id] = counts.get(effect_id, 0) + 1
                return effect_id
        return None

    for scene in scenes:
        plan = select_effects(scene, theme, project_id)
        role = str(scene["role"])
        preferred_effect = plan["effects"][0]
        chosen_effect = choose(preferred_effect, "editorial", role)
        plan["effects"] = [chosen_effect] if chosen_effect else []
        if chosen_effect and chosen_effect != preferred_effect:
            plan["fallback"] = [chosen_effect]
        preferred_transition = TRANSITIONS[role]
        chosen_transition = choose(preferred_transition, "transition", role)
        if chosen_transition:
            plan["transition_out"] = chosen_transition
            if chosen_transition != preferred_transition:
                plan["fallback"].append(chosen_transition)
        else:
            plan.pop("transition_out", None)
        plans.append(plan)
    return plans

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(); parser.add_argument("scene"); parser.add_argument("--project-id", default="default"); parser.add_argument("--theme")
    args = parser.parse_args()
    scene = json.loads(Path(args.scene).read_text(encoding="utf-8"))
    theme = json.loads(Path(args.theme).read_text()) if args.theme else None
    selected = select_project(scene, theme, args.project_id) if isinstance(scene, list) else select_effects(scene, theme, args.project_id)
    print(json.dumps(selected, sort_keys=True))
