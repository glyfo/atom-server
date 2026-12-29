from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from atom_server.voice_runtime import EXPECTED_PACKAGES, VOICE_MANIFEST, VOICE_RUNTIME_VERSION, VoiceRuntimeManager, transcript_srt


class VoiceRuntimeTests(unittest.TestCase):
    def test_expected_torch_pin_includes_the_cpu_wheel_local_version(self):
        self.assertEqual("2.2.2+cpu", EXPECTED_PACKAGES["torch"])

    def test_runtime_is_blocked_until_every_pinned_file_and_package_is_present_and_verified(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = VoiceRuntimeManager(Path(directory))
            self.assertFalse(manager.status()["ready"])
            manager.root.mkdir(parents=True)
            manager.python.parent.mkdir(parents=True, exist_ok=True)
            manager.python.write_bytes(b"python")
            manifest = json.loads(VOICE_MANIFEST.read_text(encoding="utf-8"))
            files = {}
            hashes = {}
            from atom_server.voice_runtime import _hash
            for model, definition in manifest["models"].items():
                for name in definition["files"]:
                    path = manager.models / model / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes((model + name).encode())
                    relative = f"{model}/{name}"
                    files[relative], hashes[relative] = path.stat().st_size, _hash(path)
            manager.report_path.write_text(json.dumps({"schema": "atom.voice-runtime/v1", "version": VOICE_RUNTIME_VERSION, "ready": True, "models": {}, "packages": EXPECTED_PACKAGES, "files": files, "sha256": hashes}), encoding="utf-8")
            self.assertTrue(manager.status()["ready"])
            next(path for path in manager.models.rglob("*") if path.is_file()).write_bytes(b"corrupted with a different size")
            self.assertFalse(manager.status()["ready"])

    def test_transcription_alignment_emits_script_text_with_word_timing(self):
        subtitles, report = transcript_srt("Hola mundo.", [{"start": 0, "end": 1, "words": [{"word": "Hola", "start": 0.1, "end": 0.4}, {"word": "mundo", "start": 0.5, "end": 0.9}]}], 2)
        self.assertIn("Hola mundo.", subtitles)
        self.assertEqual((2, 2), (report["matched"], report["total"]))

    def test_python_runtime_only_installs_the_cpu_torch_wheel(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = VoiceRuntimeManager(Path(directory))
            with patch.object(manager, "_python_candidates", return_value=[["python"]]), patch("atom_server.voice_runtime.shutil.disk_usage", return_value=type("Usage", (), {"free": 4 * 1024**3})()):
                manager.python.parent.mkdir(parents=True, exist_ok=True)
                manager.python.write_bytes(b"python")
                manifest = json.loads(VOICE_MANIFEST.read_text(encoding="utf-8"))
                for model, definition in manifest["models"].items():
                    for name in definition["files"]:
                        path = manager.models / model / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(b"model")
                def fake_run(command, **_kwargs):
                    if len(command) > 1 and Path(command[1]).name == "voice-download-models.py":
                        for model, definition in manifest["models"].items():
                            for name in definition["files"]:
                                model_file = manager.models / model / name
                                model_file.parent.mkdir(parents=True, exist_ok=True)
                                model_file.write_bytes(b"verified model fixture")
                    if len(command) > 2 and command[1] == "-c":
                        return subprocess.CompletedProcess(command, 0, json.dumps(EXPECTED_PACKAGES), "")
                    return subprocess.CompletedProcess(command, 0, "", "")
                with patch("atom_server.voice_runtime._run", side_effect=fake_run) as mocked:
                    manager.install()
                    torch_install = next(call.args[0] for call in mocked.call_args_list if "torch==2.2.2" in call.args[0])
                    self.assertIn("https://download.pytorch.org/whl/cpu", torch_install)


if __name__ == "__main__":
    unittest.main()
