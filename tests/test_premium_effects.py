import importlib.util
import json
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

    def test_selection_is_deterministic(self):
        select = load_tool("select")
        scene = {"id": "proof-1", "role": "proof"}
        first = select.select_effects(scene, project_id="canary")
        self.assertEqual(first, select.select_effects(scene, project_id="canary"))
        self.assertEqual(["metric-grid"], first["effects"])
        self.assertEqual("whip-pan", first["transition_out"])

    def test_assembler_vendors_only_selected_effects(self):
        assemble = load_tool("assemble")
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            (project / "index.html").write_text("<html><body></body></html>")
            manifest = assemble.assemble(LIBRARY, project, {"effects": ["metric-grid"], "transition_out": "whip-pan"})
            self.assertEqual(["metric-grid", "whip-pan"], manifest["effects"])
            self.assertTrue((project / "premium-effects" / "metric-grid" / "effect.js").is_file())
            self.assertFalse((project / "premium-effects" / "kinetic-headline").exists())
            self.assertEqual("atom.premium-effects-manifest/v1", json.loads((project / "premium-effects-manifest.json").read_text())["schema"])
