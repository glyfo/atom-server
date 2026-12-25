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
    plan = {"scene_id": scene_id, "effects": [effect], "transition_out": TRANSITIONS[role], "fallback": [effect], "seed": seed, "theme": (theme or {}).get("id", "editorial-premium")}
    composition_id = scene.get("composition_id")
    if composition_id is not None:
        if not isinstance(composition_id, str) or not composition_id:
            raise ValueError("scene composition_id must be a non-empty string when present")
        plan["composition_id"] = composition_id
    return plan

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(); parser.add_argument("scene"); parser.add_argument("--project-id", default="default"); parser.add_argument("--theme")
    args = parser.parse_args()
    scene = json.loads(Path(args.scene).read_text())
    theme = json.loads(Path(args.theme).read_text()) if args.theme else None
    print(json.dumps(select_effects(scene, theme, args.project_id), sort_keys=True))
