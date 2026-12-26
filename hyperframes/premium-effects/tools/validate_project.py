#!/usr/bin/env python3
"""Validate an assembled premium-effects project before remote rendering."""
from __future__ import annotations

import hashlib
import json
import sys
from html.parser import HTMLParser
from pathlib import Path


class CompositionParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.ids: list[str] = []

    def handle_starttag(self, _tag: str, attrs: list[tuple[str, str | None]]) -> None:
        composition_id = dict(attrs).get("data-composition-id")
        if composition_id:
            self.ids.append(composition_id)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def validate_project(project: Path) -> list[str]:
    project = project.resolve()
    errors: list[str] = []
    manifest_path = project / "premium-effects-manifest.json"
    index_path = project / "index.html"
    if not manifest_path.is_file():
        return ["premium-effects-manifest.json is missing"]
    if not index_path.is_file():
        return ["index.html is missing"]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        return [f"manifest is invalid JSON: {error.msg}"]
    if manifest.get("schema") != "atom.premium-effects-manifest/v1":
        errors.append("unsupported premium effects manifest schema")
    if manifest.get("adapter") != "hyperframes-gsap-timeline/v1":
        errors.append("missing HyperFrames GSAP timeline adapter")
    effects = manifest.get("effects")
    plans = manifest.get("plans")
    files = manifest.get("files")
    if not isinstance(effects, list) or not all(isinstance(effect, str) and effect for effect in effects):
        errors.append("manifest effects must be non-empty effect IDs")
        effects = []
    elif len(set(effects)) != len(effects):
        errors.append("manifest effects must not contain duplicates")
    if not isinstance(plans, list) or not all(isinstance(plan, dict) for plan in plans):
        errors.append("manifest plans must be objects")
        plans = []
    if not isinstance(files, list):
        errors.append("manifest files must be a list")
        files = []
    file_paths: set[str] = set()
    for record in files:
        if not isinstance(record, dict) or not isinstance(record.get("path"), str) or not isinstance(record.get("sha256"), str):
            errors.append("manifest contains an invalid file record")
            continue
        if record["path"] in file_paths:
            errors.append(f"manifest contains duplicate file record: {record['path']}")
            continue
        file_paths.add(record["path"])
        path = (project / record["path"]).resolve()
        try:
            path.relative_to(project)
        except ValueError:
            errors.append(f"manifest file escapes project: {record['path']}")
            continue
        if not path.is_file():
            errors.append(f"assembled file missing: {record['path']}")
        elif sha256(path) != record["sha256"]:
            errors.append(f"assembled file checksum mismatch: {record['path']}")

    html = index_path.read_text(encoding="utf-8")
    if html.count("<!-- atom-premium-effects:start -->") != 1 or html.count("<!-- atom-premium-effects:end -->") != 1:
        errors.append("index must contain exactly one premium integration block")
    if 'src="premium-effects/bootstrap.js"' not in html:
        errors.append("index does not load the premium bootstrap")
    if "gsap@3.15.0/dist/gsap.min.js" not in html:
        errors.append("index does not declare the pinned GSAP runtime")
    for effect_id in effects:
        if f'href="premium-effects/{effect_id}/effect.css"' not in html:
            errors.append(f"index does not load stylesheet for effect: {effect_id}")
    parser = CompositionParser()
    parser.feed(html)
    composition_ids = set(parser.ids)
    if not composition_ids:
        errors.append("index contains no data-composition-id root")
    if len(composition_ids) != len(parser.ids):
        errors.append("index contains duplicate data-composition-id values")
    required_files = {"premium-effects/bootstrap.js"}
    for effect_id in effects:
        required_files.update({
            f"premium-effects/{effect_id}/effect.js",
            f"premium-effects/{effect_id}/effect.css",
            f"premium-effects/{effect_id}/manifest.json",
        })
    for required in sorted(required_files - file_paths):
        errors.append(f"manifest does not track required assembled file: {required}")
    bindings: set[str] = set()
    planned_effects: list[str] = []
    for plan in plans:
        plan_effect_ids = plan.get("effects", [])
        if not isinstance(plan_effect_ids, list) or not all(isinstance(effect_id, str) and effect_id for effect_id in plan_effect_ids):
            errors.append("plan effects must be non-empty effect IDs")
            plan_effect_ids = []
        planned_effects.extend(plan_effect_ids)
        transition = plan.get("transition_out")
        if transition is not None:
            if not isinstance(transition, str) or not transition:
                errors.append("plan transition_out must be a non-empty effect ID")
            else:
                planned_effects.append(transition)
        if transition and transition in plan_effect_ids:
            errors.append("plan must not apply the same effect more than once")
        composition_id = plan.get("composition_id")
        if composition_id is not None:
            if not isinstance(composition_id, str) or not composition_id:
                errors.append("plan composition_id must be a non-empty string")
            elif composition_id in bindings:
                errors.append(f"duplicate plan composition_id: {composition_id}")
            else:
                bindings.add(composition_id)
                if composition_id not in composition_ids:
                    errors.append(f"plan targets missing composition: {composition_id}")
    if len(plans) > 1 and len(bindings) != len(plans):
        errors.append("multi-composition premium projects require composition_id on every plan")
    if set(planned_effects) != set(effects):
        errors.append("manifest effects do not match the selected plan effects")
    return errors


if __name__ == "__main__":
    errors = validate_project(Path(sys.argv[1]))
    if errors:
        print("\n".join(errors))
        raise SystemExit(1)
    print("premium project validation: passed")
