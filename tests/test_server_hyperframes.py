import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from atom_server import hyperframes as server_hyperframes
from atom_server import config as server_config
from atom_server import deployment as server_deployment
from atom_server import processes as server_processes
from atom_server.hyperframes import (
    HyperFramesServiceError,
    HyperFramesServiceManager,
    _installed_hyperframes_packages,
    _producer_render_body,
    _select_video_encoder,
)


class HyperFramesEncoderSelectionTest(unittest.TestCase):
    def test_deployment_start_recovers_a_job_owned_by_a_dead_process(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            state = server_config.load_state(workspace)
            state["jobs"] = {"deploy-stale": {"id": "deploy-stale", "type": "model", "target": "lfm3-1.7b", "status": "running", "created_at": 1, "owner_pid": 77, "owner_marker": "old-atom-bootstrap"}}
            server_config.save_state(workspace, state)
            config = {"deployments": {"models": {"lfm3-1.7b": {"sha256": "unused", "url": "https://example.invalid/model"}}}}
            with patch.object(server_processes, "is_owned_process", return_value=False), patch.object(server_deployment.threading, "Thread") as thread:
                job = server_deployment.DeploymentManager(workspace, config).start("model", "lfm3-1.7b")
            saved = server_config.load_state(workspace)["jobs"]
            self.assertEqual(saved["deploy-stale"]["status"], "failed")
            self.assertEqual(job["status"], "pending")
            thread.return_value.start.assert_called_once_with()

    def test_runtime_pin_requires_all_direct_runtime_packages(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            root = workspace / "hyperframes" / "node_modules"
            for package in server_hyperframes.RUNTIME_PACKAGES:
                manifest = root.joinpath(*package.split("/")) / "package.json"
                manifest.parent.mkdir(parents=True, exist_ok=True)
                manifest.write_text(json.dumps({"version": "0.10.15"}))
            manager = HyperFramesServiceManager(workspace, {"hyperframes": {"version": "0.10.15"}})
            self.assertEqual(
                _installed_hyperframes_packages(workspace),
                {"@hyperframes/producer": "0.10.15", "@hyperframes/engine": "0.10.15", "hyperframes": "0.10.15"},
            )
            self.assertIsNone(manager._runtime_install_error())

    def test_runtime_pin_rejects_a_mixed_hyperframes_install(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            root = workspace / "hyperframes" / "node_modules"
            versions = {"@hyperframes/producer": "0.10.15", "@hyperframes/engine": "0.10.14", "hyperframes": "0.10.15"}
            for package, version in versions.items():
                manifest = root.joinpath(*package.split("/")) / "package.json"
                manifest.parent.mkdir(parents=True, exist_ok=True)
                manifest.write_text(json.dumps({"version": version}))
            manager = HyperFramesServiceManager(workspace, {"hyperframes": {"version": "0.10.15"}})
            error = manager._runtime_install_error()
            self.assertIn("expected 0.10.15", error or "")
            self.assertIn("@hyperframes/engine=0.10.14", error or "")

    def test_status_exposes_the_runtime_attestation_from_each_provider(self):
        with tempfile.TemporaryDirectory() as temporary:
            manager = HyperFramesServiceManager(Path(temporary), {"hyperframes": {"version": "0.10.15"}})
            for provider in ("cpu", "gpu"):
                report = {
                    "schema": "atom.hyperframes-runtime/v1",
                    "expected_version": "0.10.15",
                    "packages": {"@hyperframes/producer": "0.10.15"},
                }
                (manager.roots[provider][0].parent / "runtime-report.json").write_text(json.dumps(report))
            ffmpeg = {"available": True, "h264_software": True, "nvenc": True}
            with patch.object(manager, "_start", return_value={}), patch.object(manager, "_gpu_probe", return_value={"status": "hardware", "renderer": "NVIDIA RTX"}), patch.object(server_hyperframes, "_ffmpeg_features", return_value=ffmpeg):
                status = manager.status()
            self.assertEqual(status["version"], "0.10.15")
            self.assertEqual(status["providers"]["remote.cpu"]["runtime"]["expected_version"], "0.10.15")
            self.assertEqual(status["providers"]["remote.gpu"]["runtime"]["packages"]["@hyperframes/producer"], "0.10.15")

    def test_gpu_service_requires_nvidia_renderer(self):
        root = Path(__file__).resolve().parents[1]
        service = (root / "hyperframes" / "server.mjs").read_text(encoding="utf-8")
        self.assertIn('ATOM_HYPERFRAMES_REQUIRED_GPU_VENDOR', service)
        self.assertIn('remote.gpu requires ${requiredGpuVendor', service)

    def test_windows_service_disables_unstable_streaming_encoder(self):
        root = Path(__file__).resolve().parents[1]
        service = (root / "hyperframes" / "server.mjs").read_text(encoding="utf-8")
        self.assertIn('process.env.PRODUCER_ENABLE_STREAMING_ENCODE = "false"', service)

    def test_production_mp4_transfer_limit_is_256_mib(self):
        self.assertEqual(server_hyperframes.MAX_OUTPUT_BYTES, 256 * 1024 * 1024)

    def test_output_size_error_reports_actual_and_allowed_size(self):
        with self.assertRaises(HyperFramesServiceError) as raised:
            server_hyperframes._validate_output_size(257 * 1024 * 1024)
        self.assertEqual(raised.exception.code, "render_output_too_large")
        self.assertIn("257.0 MiB", str(raised.exception))
        self.assertIn("256 MiB", str(raised.exception))

    def test_empty_rendered_mp4_has_specific_error(self):
        with self.assertRaisesRegex(HyperFramesServiceError, "empty MP4"):
            server_hyperframes._validate_output_size(0)

    def test_gpu_render_forces_screenshot_capture_without_disabling_gpu_encoding(self):
        body = _producer_render_body("gpu", Path("project"), Path("output.mp4"), entry_file="index.html", fps=30, quality="high", render_ms=5000, gpu_encoding=True)
        self.assertTrue(body["forceScreenshot"])
        self.assertTrue(body["gpu"])
        self.assertEqual(body["format"], "mp4")

    def test_cpu_render_keeps_producer_capture_selection_automatic(self):
        body = _producer_render_body("cpu", Path("project"), Path("output.mp4"), entry_file="index.html", fps=30, quality="high", render_ms=5000, gpu_encoding=False)
        self.assertNotIn("forceScreenshot", body)
        self.assertFalse(body["gpu"])

    def test_cpu_prefers_software_h264_when_available(self):
        self.assertEqual(
            _select_video_encoder("cpu", {"h264_software": True, "nvenc": True}),
            {"encoder": "libx264", "gpu_encoding": False},
        )

    def test_cpu_uses_nvenc_when_lgpl_build_has_no_libx264(self):
        self.assertEqual(
            _select_video_encoder("cpu", {"h264_software": False, "nvenc": True}),
            {"encoder": "h264_nvenc", "gpu_encoding": True},
        )

    def test_gpu_prefers_nvenc_without_changing_browser_mode(self):
        self.assertEqual(
            _select_video_encoder("gpu", {"h264_software": True, "nvenc": True}),
            {"encoder": "h264_nvenc", "gpu_encoding": True},
        )

    def test_explicit_unavailable_gpu_encoder_fails_before_render(self):
        with self.assertRaisesRegex(HyperFramesServiceError, "does not provide h264_nvenc"):
            _select_video_encoder("cpu", {"h264_software": True, "nvenc": False}, True)

    def test_explicit_software_encoder_does_not_silently_fall_back(self):
        with self.assertRaisesRegex(HyperFramesServiceError, "does not provide libx264"):
            _select_video_encoder("cpu", {"h264_software": False, "nvenc": True}, False)

    def test_no_supported_encoder_is_reported_as_unavailable(self):
        with self.assertRaisesRegex(HyperFramesServiceError, "no supported H.264 encoder"):
            _select_video_encoder("cpu", {"h264_software": False, "nvenc": False})

    def test_gpu_encode_requires_boolean(self):
        with self.assertRaisesRegex(HyperFramesServiceError, "must be a boolean"):
            _select_video_encoder("cpu", {"h264_software": True, "nvenc": True}, "yes")

    def test_ffmpeg_feature_probe_detects_independent_h264_encoders(self):
        def run(args, **kwargs):
            if args[-1] == "-encoders":
                return type("Result", (), {"stdout": " V....D libx264 H.264\n V....D h264_nvenc NVIDIA NVENC H.264", "stderr": "", "returncode": 0})()
            return type("Result", (), {"stdout": "ffmpeg version test", "stderr": "", "returncode": 0})()

        with patch.object(server_hyperframes.shutil, "which", side_effect=lambda name: f"/bin/{name}"), patch.object(server_hyperframes.subprocess, "run", side_effect=run):
            features = server_hyperframes._ffmpeg_features()
        self.assertTrue(features["available"])
        self.assertTrue(features["h264_software"])
        self.assertTrue(features["nvenc"])


class HyperFramesProcessRecoveryTest(unittest.TestCase):
    def test_stop_escalates_to_win32_terminate_for_owned_process(self):
        record = {"pid": 25600, "marker": "atom-hyperframes-gpu", "executable": r"C:\\Atom\\node.exe"}
        with patch.object(server_processes, "pid_alive", side_effect=[True, True, True]), patch.object(server_processes, "is_owned_process", return_value=True), patch.object(server_hyperframes.subprocess, "run", return_value=type("Result", (), {"returncode": 0, "stderr": "", "stdout": ""})()), patch.object(server_hyperframes.time, "monotonic", side_effect=[0, 6]), patch.object(server_hyperframes.time, "sleep"), patch.object(server_processes, "_windows_terminate_pid", return_value=(True, None)) as terminate:
            stopped, error = server_hyperframes._stop_owned_hyperframes_process(25600, record, record["executable"], windows=True)
        self.assertTrue(stopped)
        self.assertIsNone(error)
        terminate.assert_called_once_with(25600, "atom-hyperframes-gpu")

    def test_stop_does_not_terminate_a_reused_pid(self):
        record = {"pid": 25600, "marker": "atom-hyperframes-gpu", "executable": r"C:\\Atom\\node.exe"}
        with patch.object(server_processes, "pid_alive", side_effect=[True, True, True]), patch.object(server_processes, "is_owned_process", side_effect=[True, False]), patch.object(server_hyperframes.subprocess, "run", return_value=type("Result", (), {"returncode": 0, "stderr": "", "stdout": ""})()), patch.object(server_hyperframes.time, "monotonic", side_effect=[0, 6]), patch.object(server_hyperframes.time, "sleep"), patch.object(server_processes, "_windows_terminate_pid") as terminate:
            stopped, error = server_hyperframes._stop_owned_hyperframes_process(25600, record, record["executable"], windows=True)
        self.assertTrue(stopped)
        self.assertIsNone(error)
        terminate.assert_not_called()

    def test_stop_reports_win32_termination_failure(self):
        record = {"pid": 25600, "marker": "atom-hyperframes-gpu", "executable": r"C:\\Atom\\node.exe"}
        with patch.object(server_processes, "pid_alive", side_effect=[True, True, True]), patch.object(server_processes, "is_owned_process", return_value=True), patch.object(server_hyperframes.subprocess, "run", return_value=type("Result", (), {"returncode": 1, "stderr": "taskkill denied", "stdout": ""})()), patch.object(server_hyperframes.time, "monotonic", side_effect=[0, 6]), patch.object(server_hyperframes.time, "sleep"), patch.object(server_processes, "_windows_terminate_pid", return_value=(False, "TerminateProcess failed with Windows error 5")):
            stopped, error = server_hyperframes._stop_owned_hyperframes_process(25600, record, record["executable"], windows=True)
        self.assertFalse(stopped)
        self.assertIn("Windows error 5", error)

    def test_dead_windows_pid_clears_saved_producer_record_without_killing(self):
        class Process:
            def poll(self):
                return 1

        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            workspace.mkdir(exist_ok=True)
            (workspace / "hyperframes-processes.json").write_text(json.dumps({"gpu": {"pid": 42360, "marker": "atom-hyperframes-old", "executable": r"C:\\Atom\\node.exe"}}))
            manager = HyperFramesServiceManager(workspace, {})
            with patch.object(server_processes, "pid_alive", return_value=False), patch.object(subprocess, "run") as run:
                manager._stop_orphan("gpu")
            run.assert_not_called()
            self.assertNotIn("gpu", json.loads((workspace / "hyperframes-processes.json").read_text()))

    def test_running_unverifiable_process_is_not_stopped(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            (workspace / "hyperframes-processes.json").write_text(json.dumps({"gpu": {"pid": 42360, "marker": "missing-marker", "executable": r"C:\\Atom\\node.exe"}}))
            manager = HyperFramesServiceManager(workspace, {})
            with patch.object(server_processes, "pid_alive", return_value=True), patch.object(server_processes, "is_owned_process", return_value=False), patch.object(server_processes, "process_executable", return_value=r"C:\\Other\\node.exe"), patch.object(subprocess, "run") as run:
                with self.assertRaisesRegex(HyperFramesServiceError, "left it running"):
                    manager._stop_orphan("gpu")
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
