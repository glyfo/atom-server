import importlib.util
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIBRARY = ROOT / "hyperframes" / "premium-effects"

def load_tool(name: str):
    path = LIBRARY / "tools" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module

class PremiumEffectsTests(unittest.TestCase):
    def test_catalog_passes_offline_policy(self):
        validate = load_tool("validate")
        self.assertEqual([], validate.validate_catalog(LIBRARY / "catalog.json"))

    def test_catalog_rejects_effects_without_the_runtime_contract(self):
        validate = load_tool("validate")
        with tempfile.TemporaryDirectory() as temporary:
            library = Path(temporary) / "premium-effects"
            shutil.copytree(LIBRARY, library)
            (library / "effects" / "metric-grid" / "effect.js").write_text("export const nope = true")
            errors = validate.validate_catalog(library / "catalog.json")
            self.assertIn("metric-grid: effect.js must export attach", errors)
            self.assertIn("metric-grid: checksum mismatch", errors)

    def test_selection_is_deterministic(self):
        select = load_tool("select")
        scene = {"id": "proof-1", "role": "proof"}
        first = select.select_effects(scene, project_id="canary")
        self.assertEqual(first, select.select_effects(scene, project_id="canary"))
        self.assertEqual(["metric-grid"], first["effects"])
        self.assertEqual("whip-pan", first["transition_out"])

    def test_every_role_selects_a_plan_that_assembles(self):
        select = load_tool("select")
        assemble = load_tool("assemble")
        for role in ("hook", "proof", "process", "image", "cta"):
            with self.subTest(role=role), tempfile.TemporaryDirectory() as temporary:
                project = Path(temporary)
                (project / "index.html").write_text('<html><body><main data-composition-id="one" data-duration="2"></main></body></html>')
                assemble.assemble(LIBRARY, project, select.select_effects({"id": role, "role": role}))

    def test_selection_preserves_explicit_composition_binding(self):
        select = load_tool("select")
        plan = select.select_effects({"id": "proof-1", "role": "proof", "composition_id": "scene-proof"}, project_id="canary")
        self.assertEqual("scene-proof", plan["composition_id"])

    def test_project_selection_honors_effect_caps_with_catalog_fallbacks(self):
        select = load_tool("select")
        scenes = [{"id": f"proof-{index}", "role": "proof", "composition_id": f"proof-{index}"} for index in range(5)]
        plans = select.select_project(scenes, project_id="campaign")
        self.assertEqual(["metric-grid", "metric-grid", "caption-keyword", "caption-keyword", ""], [plan["effects"][0] if plan["effects"] else "" for plan in plans])
        self.assertEqual(["whip-pan", "whip-pan", "cinematic-zoom", "cinematic-zoom", None], [plan.get("transition_out") for plan in plans])
        assemble = load_tool("assemble")
        validate_project = load_tool("validate_project")
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            roots = "".join(f'<main data-composition-id="proof-{index}" data-duration="2"></main>' for index in range(5))
            (project / "index.html").write_text(f"<html><body>{roots}</body></html>")
            assemble.assemble(LIBRARY, project, plans)
            self.assertEqual([], validate_project.validate_project(project))

    def test_assembler_vendors_only_selected_effects(self):
        assemble = load_tool("assemble")
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            (project / "index.html").write_text("<html><body></body></html>")
            manifest = assemble.assemble(LIBRARY, project, {"effects": ["metric-grid"], "transition_out": "whip-pan"})
            self.assertEqual(["metric-grid", "whip-pan"], manifest["effects"])
            self.assertTrue((project / "premium-effects" / "metric-grid" / "effect.js").is_file())
            self.assertFalse((project / "premium-effects" / "kinetic-headline").exists())
            generated = json.loads((project / "premium-effects-manifest.json").read_text())
            self.assertEqual("atom.premium-effects-manifest/v1", generated["schema"])
            self.assertEqual("hyperframes-gsap-timeline/v1", generated["adapter"])
            bootstrap = (project / "premium-effects" / "bootstrap.js").read_text()
            self.assertIn('window.__timelines[compositionId] = timeline', bootstrap)
            self.assertIn('attach0', bootstrap)
            self.assertIn('attach1', bootstrap)
            self.assertIn('Math.max(0, duration - transitionDuration)', bootstrap)

    def test_assembler_is_repeatable_and_replaces_legacy_tags(self):
        assemble = load_tool("assemble")
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            (project / "index.html").write_text('<html><body><main data-composition-id="canary" data-duration="2"></main></body></html>')
            first = {"effects": ["metric-grid"], "transition_out": "whip-pan"}
            second = {"effects": ["kinetic-headline"], "transition_out": "light-leak"}
            assemble.assemble(LIBRARY, project, first)
            assemble.assemble(LIBRARY, project, second)
            html = (project / "index.html").read_text()
            self.assertEqual(1, html.count("atom-premium-effects:start"))
            self.assertNotIn("metric-grid/effect.css", html)
            self.assertIn("kinetic-headline/effect.css", html)
            self.assertIn("gsap@3.15.0/dist/gsap.min.js", html)
            self.assertIn("premium-effects/bootstrap.js", html)
            self.assertFalse((project / "premium-effects" / "metric-grid").exists())

    def test_assembler_binds_each_plan_to_its_composition(self):
        assemble = load_tool("assemble")
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            (project / "index.html").write_text('<html><body><main data-composition-id="hook" data-duration="2"></main><main data-composition-id="proof" data-duration="2"></main></body></html>')
            plans = [
                {"composition_id": "hook", "effects": ["kinetic-headline"], "transition_out": "light-leak"},
                {"composition_id": "proof", "effects": ["metric-grid"], "transition_out": "whip-pan"},
            ]
            assemble.assemble(LIBRARY, project, plans)
            bootstrap = (project / "premium-effects" / "bootstrap.js").read_text()
            self.assertIn('"composition_id":"hook"', bootstrap)
            self.assertIn('"composition_id":"proof"', bootstrap)
            self.assertIn("plans for multiple compositions require composition_id", bootstrap)
            self.assertIn("window.__timelines[compositionId] ||", bootstrap)

    def test_generated_bootstrap_executes_for_multiple_compositions(self):
        assemble = load_tool("assemble")
        runtime = ROOT / "tests" / "premium_effects_runtime.mjs"
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            (project / "package.json").write_text('{"type":"module"}')
            (project / "index.html").write_text('<html><body><main data-composition-id="hook"></main><main data-composition-id="proof"></main></body></html>')
            assemble.assemble(LIBRARY, project, [
                {"composition_id": "hook", "effects": ["kinetic-headline"], "transition_out": "light-leak"},
                {"composition_id": "proof", "effects": ["metric-grid"], "transition_out": "whip-pan"},
            ])
            result = subprocess.run(["node", str(runtime), str(project / "premium-effects" / "bootstrap.js")], check=True, capture_output=True, text=True)
            payload = json.loads(result.stdout)
            self.assertEqual(["hook", "proof"], [item["compositionId"] for item in payload["bindings"]])
            self.assertIn(1.7, payload["starts"])
            self.assertIn(1.75, payload["starts"])

    def test_assembler_rejects_ambiguous_or_malformed_plan_bindings(self):
        assemble = load_tool("assemble")
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            (project / "index.html").write_text("<html><body></body></html>")
            with self.assertRaisesRegex(ValueError, "duplicate plan composition_id"):
                assemble.assemble(LIBRARY, project, [
                    {"composition_id": "scene", "effects": ["metric-grid"]},
                    {"composition_id": "scene", "effects": ["flow-rail"]},
                ])
            with self.assertRaisesRegex(ValueError, "transition_out"):
                assemble.assemble(LIBRARY, project, {"effects": ["metric-grid"], "transition_out": 1})

    def test_assembler_rejects_invalid_plan_without_modifying_project(self):
        assemble = load_tool("assemble")
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            index = project / "index.html"
            index.write_text('<html><body><main data-composition-id="proof"></main></body></html>')
            with self.assertRaisesRegex(ValueError, "unknown effect"):
                assemble.assemble(LIBRARY, project, {"composition_id": "proof", "effects": ["unknown"]})
            self.assertEqual('<html><body><main data-composition-id="proof"></main></body></html>', index.read_text())
            self.assertFalse((project / "premium-effects").exists())
            with self.assertRaisesRegex(ValueError, "missing composition"):
                assemble.assemble(LIBRARY, project, {"composition_id": "missing", "effects": ["metric-grid"]})
            self.assertFalse((project / "premium-effects").exists())

    def test_preflight_requires_complete_file_manifest(self):
        assemble = load_tool("assemble")
        validate_project = load_tool("validate_project")
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            (project / "index.html").write_text('<html><body><main data-composition-id="proof"></main></body></html>')
            assemble.assemble(LIBRARY, project, {"composition_id": "proof", "effects": ["metric-grid"]})
            manifest_path = project / "premium-effects-manifest.json"
            manifest = json.loads(manifest_path.read_text())
            manifest["files"] = [record for record in manifest["files"] if record["path"] != "premium-effects/metric-grid/effect.js"]
            manifest_path.write_text(json.dumps(manifest))
            self.assertIn("manifest does not track required assembled file: premium-effects/metric-grid/effect.js", validate_project.validate_project(project))

    def test_assembled_project_is_preflight_validated_and_tampering_is_detected(self):
        assemble = load_tool("assemble")
        validate_project = load_tool("validate_project")
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            (project / "index.html").write_text('<html><body><main data-composition-id="proof" data-duration="2"></main></body></html>')
            assemble.assemble(LIBRARY, project, {"composition_id": "proof", "effects": ["metric-grid"], "transition_out": "whip-pan"})
            self.assertEqual([], validate_project.validate_project(project))
            index = project / "index.html"
            index.write_text(index.read_text().replace('href="premium-effects/whip-pan/effect.css"', 'href="premium-effects/missing/effect.css"'))
            self.assertIn("index does not load stylesheet for effect: whip-pan", validate_project.validate_project(project))
            assemble.assemble(LIBRARY, project, {"composition_id": "proof", "effects": ["metric-grid"], "transition_out": "whip-pan"})
            (project / "premium-effects" / "metric-grid" / "effect.js").write_text("tampered")
            self.assertIn("assembled file checksum mismatch: premium-effects/metric-grid/effect.js", validate_project.validate_project(project))

    def test_preflight_reports_a_malformed_manifest_without_crashing(self):
        validate_project = load_tool("validate_project")
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            (project / "index.html").write_text("<html><body></body></html>")
            (project / "premium-effects-manifest.json").write_text(json.dumps({
                "schema": "atom.premium-effects-manifest/v1",
                "adapter": "hyperframes-gsap-timeline/v1",
                "effects": ["metric-grid"],
                "plans": [{"effects": "metric-grid", "transition_out": 1}],
                "files": [],
            }))
            errors = validate_project.validate_project(project)
            self.assertIn("plan effects must be non-empty effect IDs", errors)
            self.assertIn("plan transition_out must be a non-empty effect ID", errors)

    def test_preflight_requires_unique_effects_and_composition_roots(self):
        validate_project = load_tool("validate_project")
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            (project / "index.html").write_text('<html><body><main data-composition-id="same"></main><main data-composition-id="same"></main></body></html>')
            (project / "premium-effects-manifest.json").write_text(json.dumps({
                "schema": "atom.premium-effects-manifest/v1",
                "adapter": "hyperframes-gsap-timeline/v1",
                "effects": ["metric-grid", "metric-grid"],
                "plans": [],
                "files": [],
            }))
            errors = validate_project.validate_project(project)
            self.assertIn("manifest effects must not contain duplicates", errors)
            self.assertIn("index contains duplicate data-composition-id values", errors)
