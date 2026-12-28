"""The server is one installable package: it runs as `python -m atom_server`, and its layers import only downward."""

from __future__ import annotations

import ast
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "atom_server"
# bottom to top: a module imports only the ones before it
LAYERS = ["config", "power", "processes", "jobs", "gpu", "graphics", "motion", "music", "media_artifacts", "audio", "system", "hyperframes", "voice_runtime", "deployment", "status", "api", "cli"]


def imported_siblings(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.level == 1:
            found.update([node.module] if node.module else [alias.name for alias in node.names])
    return found


class PackageTests(unittest.TestCase):
    def test_it_runs_as_a_module_and_says_its_version(self) -> None:
        import atom_server

        done = subprocess.run([sys.executable, "-m", "atom_server", "version"], capture_output=True, text=True, env={"PYTHONPATH": str(ROOT / "src")}, timeout=30)
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual(f"atom-server {atom_server.__version__}", done.stdout.strip())

    def test_the_version_has_one_source(self) -> None:
        import atom_server
        from atom_server import config

        self.assertEqual(atom_server.__version__, config.SERVER_VERSION)
        text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('version = { attr = "atom_server.__version__" }', text)

    def test_a_module_imports_only_the_modules_below_it(self) -> None:
        problems = []
        for index, name in enumerate(LAYERS):
            above = set(LAYERS[index + 1:])
            for sibling in imported_siblings(PACKAGE / f"{name}.py") & above:
                problems.append(f"{name} imports {sibling}")
        self.assertEqual([], problems)

    def test_every_module_is_in_a_layer(self) -> None:
        self.assertEqual(sorted(LAYERS), sorted(path.stem for path in PACKAGE.glob("*.py") if path.stem not in ("__init__", "__main__", "voice-download-models", "voice-worker")))


if __name__ == "__main__":
    unittest.main()
