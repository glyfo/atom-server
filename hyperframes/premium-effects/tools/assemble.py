#!/usr/bin/env python3
"""Vendor selected local effects into a generated HyperFrames project."""
from __future__ import annotations
import hashlib
import json
import shutil
import sys
from pathlib import Path

def digest(path: Path) -> str: return hashlib.sha256(path.read_bytes()).hexdigest()

def assemble(library: Path, project: Path, plans: list[dict]) -> dict:
    library, project = library.resolve(), project.resolve()
    if isinstance(plans, dict): plans = [plans]
    if not isinstance(plans, list) or not all(isinstance(plan, dict) for plan in plans): raise ValueError("plans must be an effect plan or list of effect plans")
    catalog = json.loads((library / "catalog.json").read_text())
    entries = {entry["id"]: entry for entry in catalog["effects"]}
    selected = []
    for plan in plans:
        for effect_id in [*plan.get("effects", []), plan.get("transition_out")]:
            if effect_id and effect_id not in selected: selected.append(effect_id)
    output = project / "premium-effects"; output.mkdir(exist_ok=True)
    files = []
    for effect_id in selected:
        if effect_id not in entries: raise ValueError(f"unknown effect: {effect_id}")
        source = (library / entries[effect_id]["source"]).resolve()
        source.relative_to(library)
        destination = output / effect_id
        if destination.exists(): shutil.rmtree(destination)
        shutil.copytree(source, destination)
        for path in sorted(destination.rglob("*")):
            if path.is_file(): files.append({"path": str(path.relative_to(project)).replace("\\", "/"), "sha256": digest(path)})
    index = project / "index.html"
    html = index.read_text(encoding="utf-8")
    tags = "\n".join(f'<link rel="stylesheet" href="premium-effects/{effect_id}/effect.css"><script type="module" src="premium-effects/{effect_id}/effect.js"></script>' for effect_id in selected)
    if "</body>" not in html: raise ValueError("project index.html requires </body>")
    index.write_text(html.replace("</body>", tags + "\n</body>"), encoding="utf-8")
    manifest = {"schema": "atom.premium-effects-manifest/v1", "effects": selected, "plans": plans, "files": files}
    (project / "premium-effects-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest

if __name__ == "__main__":
    library, project, plans_file = map(Path, sys.argv[1:4])
    print(json.dumps(assemble(library, project, json.loads(plans_file.read_text())), indent=2))
