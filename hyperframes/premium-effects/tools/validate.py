#!/usr/bin/env python3
"""Reject non-portable, non-deterministic or incomplete premium effects."""
from __future__ import annotations
import hashlib
import json
import re
import sys
from pathlib import Path

BANNED = ("http://", "https://", "fetch(", "XMLHttpRequest", "WebSocket", "Date.now", "Math.random", "requestAnimationFrame", "setInterval", "autoplay")
HEX = re.compile(r"^[0-9a-f]{64}$")

def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()

def validate_catalog(catalog_path: Path) -> list[str]:
    root = catalog_path.parent
    data = json.loads(catalog_path.read_text())
    errors: list[str] = []
    seen: set[str] = set()
    for item in data.get("effects", []):
        effect_id = item.get("id")
        if not isinstance(effect_id, str) or effect_id in seen: errors.append(f"duplicate or invalid id: {effect_id}"); continue
        seen.add(effect_id)
        if not isinstance(item.get("licence"), str) or not item["licence"]: errors.append(f"{effect_id}: missing licence")
        source = root / str(item.get("source", ""))
        try: source.resolve().relative_to(root.resolve())
        except ValueError: errors.append(f"{effect_id}: source escapes library"); continue
        if not source.is_dir(): errors.append(f"{effect_id}: source directory missing"); continue
        manifest = source / "manifest.json"
        script = source / "effect.js"
        stylesheet = source / "effect.css"
        if not manifest.is_file() or not script.is_file() or not stylesheet.is_file(): errors.append(f"{effect_id}: required files missing"); continue
        script_text = script.read_text(encoding="utf-8")
        if "export function attach(" not in script_text:
            errors.append(f"{effect_id}: effect.js must export attach")
        for path in (script, stylesheet):
            if path.is_file():
                text = path.read_text(encoding="utf-8")
                for token in BANNED:
                    if token in text: errors.append(f"{effect_id}: prohibited API {token}")
        expected = item.get("sha256")
        if not isinstance(expected, str) or not HEX.fullmatch(expected): errors.append(f"{effect_id}: missing sha256")
        elif sha256(script) != expected: errors.append(f"{effect_id}: checksum mismatch")
        try:
            manifest_data = json.loads(manifest.read_text())
        except json.JSONDecodeError:
            errors.append(f"{effect_id}: manifest is invalid JSON")
            continue
        if manifest_data.get("id") != effect_id: errors.append(f"{effect_id}: manifest id mismatch")
        if manifest_data.get("layer") != item.get("layer"): errors.append(f"{effect_id}: manifest layer mismatch")
        if manifest_data.get("fallback") != item.get("fallback"): errors.append(f"{effect_id}: manifest fallback mismatch")
        if item.get("layer") == "transition" and not (0.15 <= float(manifest_data.get("duration_seconds", 0)) <= 0.8): errors.append(f"{effect_id}: transition duration out of bounds")
        if not manifest_data.get("fallback"): errors.append(f"{effect_id}: missing fallback")
    return errors

if __name__ == "__main__":
    errors = validate_catalog(Path(sys.argv[1]))
    if errors: print("\n".join(errors)); raise SystemExit(1)
    print("premium-effects policy: passed")
