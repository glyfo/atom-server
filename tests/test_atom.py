import base64
import ctypes
import hashlib
import http.client
import io
import contextlib
import os
import json
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from atom_server import api as server_api
from atom_server import cli as server_cli
from atom_server import config as server_config
from atom_server import deployment as server_deployment
from atom_server import processes as server_processes
from atom_server import status as server_status
from atom_server import system as server_system


class AtomTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.temp.name)
        server_config.initialize_workspace(self.workspace)
        config = server_config.load_config(self.workspace)
        config["host"] = "127.0.0.1"
        config["port"] = 0
        config["runtime"]["endpoint"] = "http://127.0.0.1:8080"
        server_config.atomic_write(self.workspace / "atom.json", config)
        code, _ = server_config.create_pairing(self.workspace)
        self.token, _ = server_config.consume_pairing(self.workspace, code, "test-client", "127.0.0.1")
        self.server = None
        self.thread = None

    def start_server(self):
        if self.server:
            return
        try:
            self.server = server_api.AtomHTTPServer(("127.0.0.1", 0), self.workspace)
        except PermissionError:
            self.skipTest("The execution sandbox does not allow localhost socket binding")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join()
        self.temp.cleanup()

    def request(self, method, path, body=None, token=True):
        self.start_server()
        headers = {}
        if token:
            headers["Authorization"] = "Bearer " + self.token
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, json.loads(data)

    def test_initializes_config_and_credentials_without_overwriting(self):
        config = server_config.load_config(self.workspace)
        self.assertEqual(config["id"], "atom-01")
        self.assertEqual(server_config.bundled_config()["host"], "0.0.0.0")
        self.assertEqual(server_config.bundled_config()["port"], 9077)
        self.assertEqual(server_config.bundled_config()["default_model"], "lfm3-1.7b")
        self.assertFalse(config["video"]["enabled"])
        credentials = self.workspace / "credentials.json"
        before = credentials.read_text()
        server_config.initialize_workspace(self.workspace)
        self.assertEqual(before, credentials.read_text())

    def test_a_handed_over_pairing_code_is_not_written_to_the_server_log(self):
        from unittest import mock

        with mock.patch.dict(os.environ, {"ATOM_PAIRING_CODE": "4321"}), mock.patch.object(server_cli._api, "AtomHTTPServer"), mock.patch.object(server_cli._power, "keep_awake", return_value=True), mock.patch.object(server_cli._power, "release"):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                server_cli.serve(self.workspace)
        self.assertNotIn("4321", output.getvalue())

    def test_server_message_shows_the_ip_requested_by_connect(self):
        config = server_config.load_config(self.workspace)
        config["host"] = "0.0.0.0"
        config["port"] = 9077
        with patch.object(server_status, "mac_connection_urls", return_value=["http://192.168.1.50:9077"]):
            message = server_cli.server_message(config, self.workspace)
        self.assertEqual(message, "Windows server IP: 192.168.1.50\nCreate a code: atom pair")
        self.assertIn("Create a code: atom pair", message)
        self.assertNotIn("Authentication:", message)
        self.assertNotIn("Glyfo", message)

    def test_remote_skill_catalog_reports_server_execution_locations(self):
        self.start_server()
        rendering = {"providers": {"remote.cpu": {"status": "ready"}, "remote.gpu": {"status": "ready"}}}
        with patch.object(server_system, "image_probe", return_value={}), patch.object(self.server, "graphics_status", return_value={"status": "ready", "gpu_accelerated": True}), patch.object(self.server.hyperframes, "status", return_value=rendering):
            status, body = self.request("GET", "/skills")
        self.assertEqual(status, 200)
        catalog = {item["id"]: item for item in body["skills"]}
        self.assertEqual(catalog["image.generate"]["location"], "windows-gpu")
        self.assertEqual(catalog["motion.typography"]["location"], "windows-cpu")
        self.assertEqual(catalog["motion.image"]["location"], "windows-gpu")
        self.assertEqual(catalog["music.generate"]["location"], "windows-cpu")
        self.assertEqual(catalog["audio.mix"]["location"], "windows-cpu")

    def test_media_artifact_upload_download_hash_and_delete(self):
        import hashlib
        self.start_server()
        data = b"atom-remote-media-artifact" * 1000
        expected = hashlib.sha256(data).hexdigest()
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        connection.request("POST", "/media/artifacts", body=data, headers={
            "Authorization": "Bearer " + self.token,
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(data)),
            "X-Artifact-SHA256": expected,
        })
        uploaded = connection.getresponse()
        result = json.loads(uploaded.read())
        self.assertEqual(201, uploaded.status)
        self.assertEqual({"bytes": len(data), "sha256": expected}, {"bytes": result["bytes"], "sha256": result["sha256"]})
        connection.close()
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        connection.request("GET", "/media/artifacts/" + result["id"], headers={"Authorization": "Bearer " + self.token})
        downloaded = connection.getresponse()
        self.assertEqual(200, downloaded.status)
        self.assertEqual(expected, downloaded.getheader("X-Artifact-SHA256"))
        self.assertEqual(data, downloaded.read())
        connection.close()
        status, deleted = self.request("DELETE", "/media/artifacts/" + result["id"])
        self.assertEqual(200, status)
        self.assertTrue(deleted["deleted"])

    def test_media_artifact_upload_refuses_a_hash_mismatch(self):
        self.start_server()
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        connection.request("POST", "/media/artifacts", body=b"audio", headers={
            "Authorization": "Bearer " + self.token,
            "Content-Type": "application/octet-stream",
            "Content-Length": "5",
            "X-Artifact-SHA256": "0" * 64,
        })
        response = connection.getresponse()
        self.assertEqual(422, response.status)
        self.assertEqual("media_artifact_hash_mismatch", json.loads(response.read())["error"]["code"])
        connection.close()

    def test_audio_mix_skill_consumes_artifacts_and_returns_a_remote_mp4_reference(self):
        import hashlib
        self.start_server()
        ids = {}
        for name, extension, data in (("video_artifact", ".mp4", b"input-video"), ("voice_artifact", ".wav", b"input-voice"), ("music_artifact", ".wav", b"input-music")):
            connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
            connection.request("POST", "/media/artifacts", body=data, headers={
                "Authorization": "Bearer " + self.token,
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(data)),
                "X-Artifact-SHA256": hashlib.sha256(data).hexdigest(),
                "X-Artifact-Extension": extension,
            })
            response = connection.getresponse()
            ids[name] = json.loads(response.read())["id"]
            self.assertEqual(201, response.status)
            connection.close()

        def fake_mix(_video, _voice, output, **_options):
            data = b"remote-mixed-video"
            output.write_bytes(data)
            return {"status": "succeeded", "path": str(output), "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "audio": {"measured_levels": {"integrated_lufs": -16}}}

        with patch.object(server_api.shutil, "which", return_value="/usr/bin/ffmpeg"), patch.object(server_api._audio, "mix_audio", side_effect=fake_mix):
            connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
            connection.request("POST", "/skills/run", body=json.dumps({"skill": "audio.mix", "input": ids}), headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
            response = connection.getresponse()
            result = json.loads(response.read())
        self.assertEqual(200, response.status)
        self.assertEqual("windows-cpu", result["execution"]["location"])
        self.assertEqual(".mp4", result["output"]["artifact"]["extension"])
        self.assertEqual(hashlib.sha256(b"remote-mixed-video").hexdigest(), result["output"]["artifact"]["sha256"])
        connection.close()

    def test_voice_synthesis_runs_on_the_server_and_returns_a_wav_artifact(self):
        import wave
        self.start_server()
        def fake_run(_action, request, *, timeout):
            path = Path(request["output"])
            with wave.open(str(path), "wb") as output:
                output.setnchannels(1); output.setsampwidth(2); output.setframerate(48000); output.writeframes(b"\\0\\0" * 48000)
            return {"status": "succeeded", "voice": "ef_dora", "duration_seconds": 1.0, "pronunciation": {"suspects_before": 0}}
        with patch.object(self.server.voice_runtime, "status", return_value={"ready": True}), patch.object(self.server.voice_runtime, "run", side_effect=fake_run):
            status, body = self.request("POST", "/skills/run", json.dumps({"skill": "voice.synthesis", "input": {"text": "Hola", "language": "es", "pace_wpm": 145, "target_seconds": 5}}))
        self.assertEqual(200, status)
        self.assertEqual("windows-cpu", body["execution"]["location"])
        self.assertEqual(".wav", body["output"]["artifact"]["extension"])
        self.assertEqual("ef_dora", body["metadata"]["voice"])

    def test_speech_transcription_uses_server_models_and_returns_aligned_subtitles(self):
        import io
        self.start_server()
        uploaded = self.server.media_artifacts.store(io.BytesIO(b"test video"), len(b"test video"), None, ".mp4")
        segments = [{"text": "Hola mundo", "start": 0.0, "end": 1.0, "words": [{"word": "Hola", "start": 0.0, "end": 0.45}, {"word": "mundo", "start": 0.5, "end": 1.0}]}]
        with patch.object(self.server.voice_runtime, "status", return_value={"ready": True}), patch.object(self.server.voice_runtime, "run", return_value={"language": "es", "segments": segments}) as run, patch.object(server_api._audio, "_run"), patch.object(server_api._audio, "_probe", return_value={"format": {"duration": "2.0"}}):
            status, body = self.request("POST", "/skills/run", json.dumps({"skill": "speech.transcription", "input": {"video_artifact": uploaded["id"], "script": "Hola mundo", "language": "es"}}))
        self.assertEqual(200, status)
        self.assertEqual("transcribe", run.call_args.args[0])
        self.assertEqual("windows-cpu", body["execution"]["location"])
        self.assertIn("Hola mundo", body["output"]["subtitles_srt"])

    def test_capabilities_advertise_remote_skill_and_gpu_diagnostics(self):
        status, body = self.request("GET", "/capabilities")
        self.assertEqual(status, 200)
        endpoints = body["endpoints"]
        self.assertEqual(endpoints["skills"], "GET /skills")
        self.assertEqual(endpoints["skill_execution"], "POST /skills/run")
        self.assertEqual(endpoints["media_artifacts"], "POST, GET, DELETE /media/artifacts")
        self.assertEqual(endpoints["gpu_graphics_status"], "GET /graphics/status")
        self.assertEqual(body["remote_skills"]["execution_host"], "atom-server")

    def test_remote_motion_timeline_skill_runs_on_server(self):
        project = {"title": "Test", "fps": 30, "target_duration_seconds": 1, "scenes": [{"id": "s1", "duration_seconds": 1, "headline": "A clear title", "kind": "opening", "layout": "hero-image"}]}
        status, body = self.request("POST", "/skills/run", json.dumps({"skill": "motion.typography", "input": {"project": project, "config": {}}}))
        self.assertEqual(status, 200)
        self.assertEqual(body["execution"]["host"], "atom-server")
        self.assertEqual(body["execution"]["location"], "windows-cpu")
        self.assertEqual(body["output"]["motion_plan"]["schema"], "atom.motion-plan/v1")
        self.assertIn("motion.typography", body["output"]["motion_plan"]["components"])

    def test_remote_gpu_image_skill_reports_server_gpu_execution(self):
        image = {"status": "completed", "profile": "z-image-turbo-q4", "data": [{"b64_json": "encoded"}], "gpu_metrics": {"available": True, "samples": 2}, "resource_policy": {"text_runtime_release": {"stopped": True, "elapsed_ms": 50}, "free_memory_before_generation_mb": 3100}}
        with patch.object(server_api.AtomHandler, "_generate_image", return_value=image):
            status, body = self.request("POST", "/skills/run", json.dumps({"skill": "image.generate", "input": {"prompt": "A test image"}}))
        self.assertEqual(status, 200)
        self.assertEqual(body["execution"]["location"], "windows-gpu")
        self.assertEqual(body["execution"]["backend"], "stable-diffusion.cpp/cuda")
        self.assertEqual(body["execution"]["gpu"]["samples"], 2)
        self.assertTrue(body["execution"]["resource_policy"]["text_runtime_release"]["stopped"])

    def test_remote_gpu_motion_skill_reports_hardware_backend(self):
        from atom_server import graphics as server_graphics
        result = {"status": "completed", "artifact": {"name": "frames.zip", "data_b64": "eA=="}, "execution": {"location": "windows-gpu", "backend": "WebGL2/ANGLE-D3D11", "gpu_renderer": "NVIDIA RTX"}, "manifest": {"schema": "atom.graphics-motion/v1"}}
        with patch.object(server_graphics, "render_image_motion", return_value=result), patch.object(server_system, "nvidia_info", return_value={"available": True, "name": "NVIDIA RTX", "memory_total_mb": 8000, "memory_free_mb": 7000, "driver_version": "1", "utilization_gpu_percent": 50, "memory_used_mb": 1000}):
            status, body = self.request("POST", "/skills/run", json.dumps({"skill": "motion.image", "input": {}}))
        self.assertEqual(status, 200)
        self.assertEqual(body["execution"]["backend"], "WebGL2/ANGLE-D3D11")
        self.assertEqual(body["execution"]["gpu_metrics"]["name"], "NVIDIA RTX")

    def test_a_large_response_is_delivered_whole_and_a_logged_line_says_so(self):
        image = {"status": "completed", "profile": "p", "data": [{"b64_json": "A" * (2 * 1024 * 1024)}], "gpu_metrics": {}, "resource_policy": {}}
        with patch.object(server_api.AtomHandler, "_generate_image", return_value=image), patch.object(server_config, "log_event") as log:
            status, body = self.request("POST", "/skills/run", json.dumps({"skill": "image.generate", "input": {"prompt": "A test image"}}))
        self.assertEqual(200, status)
        self.assertEqual(2 * 1024 * 1024, len(body["data"][0]["b64_json"]))
        delivered = [call for call in log.call_args_list if call.args and call.args[0] == "response delivered"]
        self.assertEqual(1, len(delivered))
        self.assertGreater(delivered[0].kwargs["bytes"], 2 * 1024 * 1024)

    def test_an_answer_that_cannot_be_delivered_is_logged_and_does_not_leave_the_thread_blocked(self):
        handler = server_api.AtomHandler.__new__(server_api.AtomHandler)
        handler.path, handler.close_connection = "/skills/run", False
        handler.send_response = lambda *args, **kwargs: None
        handler.send_header = lambda *args, **kwargs: None
        handler.end_headers = lambda: None

        class Broken:
            def write(self, body):
                raise BrokenPipeError("the client went away")

            def flush(self):
                pass

        handler.wfile = Broken()
        with patch.object(server_config, "log_event") as log:
            handler._json(200, {"a": 1})
        self.assertTrue(handler.close_connection)
        self.assertEqual("response not delivered", log.call_args.args[0])
        self.assertEqual("BrokenPipeError", log.call_args.kwargs["reason"])

    def test_a_socket_that_says_nothing_is_dropped_and_not_held_for_ever(self):
        self.assertEqual(300, server_api.AtomHandler.timeout)

    # -- the jobs of the server ----------------------------------------------------------------------------------------------
    def raw(self, method, path, body=None, headers=None):
        self.start_server()
        sent = {"Authorization": "Bearer " + self.token, **(headers or {})}
        if body is not None:
            sent["Content-Type"] = "application/json"
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        connection.request(method, path, body=json.dumps(body) if body is not None else None, headers=sent)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, response, data

    def wait_for_job(self, job_id, wanted=("succeeded", "failed", "cancelled")):
        import time as clock

        end = clock.monotonic() + 5
        while clock.monotonic() < end:
            status, _response, data = self.raw("GET", f"/jobs/{job_id}")
            state = json.loads(data)
            if state["state"] in wanted:
                return state
            clock.sleep(0.02)
        self.fail("the job did not finish")

    def png(self, size=4096):
        return b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * (size // 256)

    def generated(self, data):
        return {"status": "completed", "profile": "z-image-turbo-q4", "seed": -1, "resolved_seed": 7, "data": [{"b64_json": base64.b64encode(data).decode("ascii")}], "gpu_metrics": {"available": True, "samples": 2}, "resource_policy": {}}

    def test_the_openai_image_api_answers_with_one_base64_image(self):
        data = self.png()
        seen = {}

        def make(handler, body):
            seen.update(body)
            return self.generated(data)

        with patch.object(server_api.AtomHandler, "_generate_image", make):
            status, _response, body = self.raw("POST", "/v1/images/generations", {"prompt": "a vine row", "size": "512x768", "n": 1, "response_format": "b64_json", "model": "ignored"})
        answer = json.loads(body)
        self.assertEqual(200, status)
        self.assertEqual(base64.b64decode(answer["data"][0]["b64_json"]), data)
        self.assertIn("created", answer)
        self.assertEqual((seen["prompt"], seen["width"], seen["height"]), ("a vine row", 512, 768))

    def test_the_openai_image_api_refuses_what_atom_does_not_make(self):
        for body in ({"prompt": "a", "n": 2}, {"prompt": "a", "response_format": "url"}, {"prompt": "a", "size": "big"}, {"size": "512x512"}):
            status, _response, _body = self.raw("POST", "/v1/images/generations", body)
            self.assertEqual(400, status, body)
        self.assertEqual(401, self.request("POST", "/v1/images/generations", json.dumps({"prompt": "a"}), token=False)[0])

    def test_the_open_inference_protocol_health_routes_answer_live_and_ready(self):
        status, _response, body = self.raw("GET", "/v2/health/live")
        self.assertEqual((200, {"live": True}), (status, json.loads(body)))
        status, _response, body = self.raw("GET", "/v2/health/ready")
        self.assertIn(status, (200, 503))
        self.assertEqual(status == 200, json.loads(body)["ready"])
        self.assertEqual(401, self.request("GET", "/v2/health/live", token=False)[0])

    def test_an_image_job_answers_at_once_and_its_result_is_downloaded_whole_or_in_parts_and_checked(self):
        import hashlib

        data = self.png()
        with patch.object(server_api.JobShim, "_generate_image", return_value=self.generated(data)):
            status, response, body = self.raw("POST", "/jobs", {"kind": "image", "input": {"prompt": "a vine row"}, "idempotency_key": "one"}, {"X-Request-Id": "req-123"})
            self.assertEqual(202, status)
            self.assertEqual("req-123", response.getheader("X-Request-Id"))
            created = json.loads(body)
            self.assertTrue(created["created"])
            done = self.wait_for_job(created["id"])
        self.assertEqual(("succeeded", len(data), hashlib.sha256(data).hexdigest(), "image/png"), (done["state"], done["result"]["bytes"], done["result"]["sha256"], done["result"]["media_type"]))
        status, response, whole = self.raw("GET", f"/jobs/{created['id']}/result")
        self.assertEqual((200, data, done["result"]["sha256"], "bytes"), (status, whole, response.getheader("X-Content-SHA256"), response.getheader("Accept-Ranges")))
        status, response, part = self.raw("GET", f"/jobs/{created['id']}/result", headers={"Range": "bytes=100-199"})
        self.assertEqual((206, data[100:200], f"bytes 100-199/{len(data)}"), (status, part, response.getheader("Content-Range")))
        status, _response, tail = self.raw("GET", f"/jobs/{created['id']}/result", headers={"Range": "bytes=-16"})
        self.assertEqual((206, data[-16:]), (status, tail))
        self.assertEqual(416, self.raw("GET", f"/jobs/{created['id']}/result", headers={"Range": f"bytes={len(data)}-"})[0])

    def test_the_recent_jobs_are_listed_with_how_long_each_waited_and_how_long_the_node_worked(self):
        with patch.object(server_api.JobShim, "_generate_image", return_value=self.generated(self.png())):
            created = json.loads(self.raw("POST", "/jobs", {"kind": "image", "input": {"prompt": "a vine row"}, "idempotency_key": "listed"})[2])
            self.wait_for_job(created["id"])
        status, _response, body = self.raw("GET", "/jobs?limit=5")
        listed = json.loads(body)["jobs"]
        self.assertEqual(200, status)
        mine = next(item for item in listed if item["id"] == created["id"])
        self.assertEqual("succeeded", mine["state"])
        self.assertGreaterEqual(mine["queue_seconds"], 0.0)  # waited in the queue
        self.assertGreaterEqual(mine["run_seconds"], 0.0)  # the node worked
        self.assertIn("execution", mine["result"])

    def test_a_retry_with_the_same_key_is_the_same_job(self):
        with patch.object(server_api.JobShim, "_generate_image", return_value=self.generated(self.png())):
            first = json.loads(self.raw("POST", "/jobs", {"kind": "image", "input": {"prompt": "a"}, "idempotency_key": "same"})[2])
            status, _response, body = self.raw("POST", "/jobs", {"kind": "image", "input": {"prompt": "a"}, "idempotency_key": "same"})
            second = json.loads(body)
            self.wait_for_job(first["id"])
        self.assertEqual((200, first["id"], False), (status, second["id"], second["created"]))

    def test_a_job_that_fails_says_why_and_has_no_result(self):
        error = server_config.AtomError("GPU memory is busy", 429, "gpu_busy")
        with patch.object(server_api.JobShim, "_generate_image", side_effect=error):
            created = json.loads(self.raw("POST", "/jobs", {"kind": "image", "input": {"prompt": "a"}})[2])
            done = self.wait_for_job(created["id"])
        self.assertEqual(("failed", "gpu_busy"), (done["state"], done["error"]["code"]))
        self.assertEqual(409, self.raw("GET", f"/jobs/{created['id']}/result")[0])

    def test_a_job_that_is_asked_to_stop_is_cancelled(self):
        import threading as threads

        entered, release = threads.Event(), threads.Event()

        def slow(handler, body):
            entered.set()
            release.wait(5)
            handler.job.check_cancelled()
            return self.generated(self.png())

        with patch.object(server_api.JobShim, "_generate_image", slow):
            created = json.loads(self.raw("POST", "/jobs", {"kind": "image", "input": {"prompt": "a"}})[2])
            entered.wait(3)
            status, _response, body = self.raw("DELETE", f"/jobs/{created['id']}")
            release.set()
            done = self.wait_for_job(created["id"])
        self.assertEqual(200, status)
        self.assertEqual("cancelled", done["state"])

    def test_what_is_running_and_who_waits_is_in_the_status_and_the_version_of_the_api(self):
        import threading as threads

        entered, release = threads.Event(), threads.Event()

        def slow(handler, body):
            entered.set()
            release.wait(5)
            return self.generated(self.png())

        with patch.object(server_api.JobShim, "_generate_image", slow):
            created = json.loads(self.raw("POST", "/jobs", {"kind": "image", "input": {"prompt": "a"}})[2])
            entered.wait(3)
            report = json.loads(self.raw("GET", "/status")[2])
            release.set()
            self.wait_for_job(created["id"])
        self.assertEqual("1", report["api_version"])
        running = [job for job in report["activity"]["jobs"] if job["id"] == created["id"]]
        self.assertEqual(["running"], [job["state"] for job in running])
        self.assertEqual("image", report["activity"]["gpu"]["holders"][0]["kind"])
        self.assertEqual(created["id"], report["activity"]["gpu"]["holders"][0]["owner"])

    def test_bad_jobs_are_refused_and_an_unknown_one_is_not_found(self):
        self.assertEqual(400, self.raw("POST", "/jobs", {"kind": "video", "input": {}})[0])
        self.assertEqual(400, self.raw("POST", "/jobs", {"kind": "image", "input": "x"})[0])
        self.assertEqual(400, self.raw("POST", "/jobs", {"kind": "image", "input": {}, "idempotency_key": ""})[0])
        self.assertEqual(404, self.raw("GET", "/jobs/job-nope")[0])
        self.assertEqual(404, self.raw("DELETE", "/jobs/job-nope")[0])
        self.assertEqual(404, self.raw("DELETE", "/models/x")[0])
        self.assertEqual(401, self.request("GET", "/jobs/job-nope", token=False)[0])

    def test_a_request_gets_an_id_when_it_does_not_bring_one_and_health_and_ready_say_what_they_mean(self):
        status, response, body = self.raw("GET", "/health")
        self.assertEqual((200, "ok", "1"), (status, json.loads(body)["status"], json.loads(body)["api_version"]))
        self.assertGreaterEqual(len(response.getheader("X-Request-Id")), 8)
        ready = json.loads(self.raw("GET", "/ready")[2])
        self.assertEqual({"ready", "bootstrap", "capabilities_ready", "capabilities_idle"}, set(ready))
        self.assertIsInstance(ready["ready"], bool)

    def test_a_deployment_job_is_still_read_where_it_was(self):
        state = server_config.load_state(self.workspace)
        state["jobs"] = {"deploy-1": {"id": "deploy-1", "status": "completed"}}
        server_config.save_state(self.workspace, state)
        status, _response, body = self.raw("GET", "/jobs/deploy-1")
        self.assertEqual((200, "completed"), (status, json.loads(body)["status"]))

    def test_pairing_issues_one_client_token(self):
        code, _ = server_config.create_pairing(self.workspace)
        self.assertRegex(code, r"^\d{4}$")
        with patch.object(server_config, "log_event") as log:
            status, body = self.request("POST", "/pair", json.dumps({"code": code, "name": "alex-mac"}), token=False)
        self.assertEqual(status, 201)
        self.assertGreaterEqual(len(body["token"]), 24)
        self.assertEqual(body["client"]["name"], "alex-mac")
        log.assert_called_once_with("client paired", client="alex-mac", address="127.0.0.1")
        self.assertEqual(self.request("GET", "/health", token=False)[0], 401)
        self.token = body["token"]
        self.assertEqual(self.request("GET", "/health")[0], 200)
        self.assertEqual(self.request("POST", "/pair", json.dumps({"code": code, "name": "other"}), token=False)[0], 401)

    def test_pairing_code_is_invalidated_after_five_failed_attempts(self):
        code, _ = server_config.create_pairing(self.workspace)
        wrong_code = "9999" if code != "9999" else "0000"
        for _ in range(5):
            with self.assertRaises(server_config.AtomError):
                server_config.consume_pairing(self.workspace, wrong_code, "wrong-client", "127.0.0.1")
        with self.assertRaisesRegex(server_config.AtomError, "No active pairing code"):
            server_config.consume_pairing(self.workspace, code, "test-client", "127.0.0.1")



























    def test_revoke_client_invalidates_token(self):
        code, _ = server_config.create_pairing(self.workspace)
        token, client = server_config.consume_pairing(self.workspace, code, "alex-mac", "127.0.0.1")
        self.assertTrue(server_config.token_is_valid(server_config.load_credentials(self.workspace), token))
        revoked = server_config.revoke_client(self.workspace, client["id"])
        self.assertEqual(revoked["name"], "alex-mac")
        self.assertFalse(server_config.token_is_valid(server_config.load_credentials(self.workspace), token))

    def test_migrates_legacy_token_to_hash(self):
        legacy = "legacy-token-value-that-is-long-enough"
        server_config.atomic_write(self.workspace / "credentials.json", {"token": legacy, "created_at": 1})
        credentials = server_config.load_credentials(self.workspace)
        self.assertNotIn("token", credentials)
        self.assertTrue(server_config.token_is_valid(credentials, legacy))

    def test_health_authentication(self):
        self.assertEqual(self.request("GET", "/health", token=False)[0], 401)
        status, body = self.request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["package"], "atom-server")
        self.assertEqual(body["version"], server_config.SERVER_VERSION)

    def test_logs_requires_authentication_and_returns_tails(self):
        (self.workspace / "logs" / "bootstrap.log").write_text("\n".join(f"line {number}" for number in range(150)), encoding="utf-8")
        self.assertEqual(self.request("GET", "/logs", token=False)[0], 401)
        status, body = self.request("GET", "/logs")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["logs"]["bootstrap.log"]), 120)
        self.assertEqual(body["logs"]["bootstrap.log"][0], "line 30")

    def test_system_and_unknown_endpoint(self):
        with patch.object(server_system, "runtime_connected", return_value=False):
            status, body = self.request("GET", "/system")
        self.assertEqual(status, 200)
        self.assertIn("gpu", body)
        self.assertIn("software", body)
        status, body = self.request("GET", "/status")
        self.assertEqual(status, 200)
        self.assertIn("server", body)
        self.assertIn("capabilities", body)
        self.assertEqual(self.request("GET", "/missing")[0], 404)

    def test_invalid_json_and_request_size(self):
        self.assertEqual(self.request("POST", "/run", b"{")[0], 400)
        self.start_server()
        with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=3) as connection:
            request = (
                "POST /run HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.server.server_port}\r\n"
                f"Authorization: Bearer {self.token}\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {server_config.MAX_BODY + 1}\r\n\r\n"
            )
            connection.sendall(request.encode("ascii"))
            response = http.client.HTTPResponse(connection)
            response.begin()
            self.assertEqual(response.status, 413)
            self.assertEqual(json.loads(response.read())["error"]["code"], "request_too_large")

    def test_models_uses_mocked_runtime(self):
        state = server_config.load_state(self.workspace)
        state["models"] = {"local": {"path": "C:/model.gguf", "managed": True}}
        server_config.save_state(self.workspace, state)
        with patch.object(server_system, "runtime_request", return_value=(200, {"data": [{"id": "external"}]})):
            status, body = self.request("GET", "/models")
        self.assertEqual(status, 200)
        self.assertEqual(body["installed"][0]["id"], "local")
        self.assertEqual(body["available"][0]["id"], "external")

    def test_run_forwards_prompt_and_translates_response(self):
        state = server_config.load_state(self.workspace)
        state["models"]["lfm3-1.7b"] = {"path": "C:/model.gguf", "managed": True}
        server_config.save_state(self.workspace, state)
        response = {"choices": [{"message": {"content": "Hello from llama"}}], "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}}
        with patch.object(server_api.AtomHandler, "_load_registered_model"), patch.object(server_system, "runtime_request", return_value=(200, response)) as request:
            status, body = self.request("POST", "/run", b'{"model":"lfm3-1.7b","input":{"prompt":"Hello","max_tokens":12}}')
        self.assertEqual(status, 200)
        self.assertEqual(body["output"]["text"], "Hello from llama")
        self.assertEqual({key: value for key, value in body["usage"].items() if key != "performance"}, {**response["usage"], "source": "llama.cpp.usage"})
        self.assertGreaterEqual(body["usage"]["performance"]["server_elapsed_ms"], 0)
        self.assertIn("gpu", body["usage"]["performance"])
        self.assertEqual(request.call_args.args[2], "/v1/chat/completions")

    def test_openai_chat_forwards_runtime_token_usage(self):
        response = {"choices": [{"message": {"content": "Hello"}}], "usage": {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9}}
        with patch.object(server_api.AtomHandler, "_load_registered_model"), patch.object(server_system, "runtime_request", return_value=(200, response)) as request:
            status, body = self.request("POST", "/v1/chat/completions", json.dumps({"model": "lfm3-1.7b", "messages": [{"role": "system", "content": "Answer briefly."}, {"role": "user", "content": "Say hello"}], "max_tokens": 256, "chat_template_kwargs": {"enable_thinking": False}}))
        self.assertEqual(status, 200)
        self.assertEqual(body["usage"]["prompt_tokens"], response["usage"]["prompt_tokens"])
        self.assertEqual(body["usage"]["source"], "llama.cpp.usage")
        self.assertIn("performance", body["usage"])
        forwarded = request.call_args.args[3]
        self.assertEqual(forwarded["messages"][0]["role"], "system")
        self.assertEqual(forwarded["chat_template_kwargs"], {"enable_thinking": False})
        self.assertEqual(forwarded["max_tokens"], 256)

    def test_decision_and_extraction_forward_runtime_token_usage(self):
        decision_runtime = {"answers": {"refund": {"type": "noul", "noul": 0.8}}, "usage": {"input_tokens": 6, "output_tokens": 0}}
        with patch.object(server_api.AtomHandler, "_load_registered_model"), patch.object(server_system, "runtime_request", return_value=(200, decision_runtime)):
            status, decision = self.request("POST", "/decide", json.dumps({"model": "d1-3b", "state": "Refund the duplicate charge.", "questions": {"refund": {"type": "noul", "instructions": "Is a refund requested?"}}}))
        self.assertEqual(status, 200)
        self.assertEqual(decision["decisions"]["usage"]["input_tokens"], 6)
        self.assertIn("performance", decision["decisions"]["usage"])

        extraction_runtime = {"choices": [{"message": {"content": '{"invoice_number":"1042","vendor":"Acme","total":85}'}}], "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}}
        with patch.object(server_api.AtomHandler, "_load_registered_model"), patch.object(server_system, "runtime_request", return_value=(200, extraction_runtime)):
            status, extraction = self.request("POST", "/extract", json.dumps({"document": "Invoice 1042 from Acme, total $85.", "template": {"invoice_number": "string", "vendor": "string", "total": "number"}}))
        self.assertEqual(status, 200)
        self.assertEqual(extraction["usage"]["prompt_tokens"], extraction_runtime["usage"]["prompt_tokens"])
        self.assertIn("performance", extraction["usage"])

    def test_run_reports_runtime_failure(self):
        with patch.object(server_system, "runtime_connected", return_value=False):
            status, body = self.request("POST", "/run", b'{"model":"x","input":{"prompt":"Hello"}}')
        self.assertEqual(status, 503)
        self.assertEqual(body["error"]["code"], "runtime_unavailable")

    def test_video_request_supplies_a_motion_focused_negative_prompt(self):
        config = server_config.load_config(self.workspace)
        config["video"]["enabled"] = True
        server_config.atomic_write(self.workspace / "atom.json", config)
        state = server_config.load_state(self.workspace)
        state["video_profile"] = {"ready": True, "components": {}}
        state["video_profiles"] = {"wan21-vace-1.3b-q4km": {"ready": True, "components": {}}}
        server_config.save_state(self.workspace, state)
        generated = {"result": {"b64_json": "encoded-video", "mime_type": "video/webm", "fps": 16, "frame_count": 49}}
        with patch.object(server_system, "image_model_catalog_paths", return_value=set()), patch.object(server_system, "video_profile_catalogued", return_value=True), patch.object(server_api.AtomHandler, "_profile_model_files", return_value={"diffusion_model": "wan/model.gguf"}), patch.object(server_api.AtomHandler, "_native_generation", return_value=generated) as generate:
            status, body = self.request("POST", "/video", json.dumps({"prompt": "A climber crosses a windy ridge.", "width": 768, "height": 432, "video_frames": 49, "fps": 16, "steps": 20}))
        self.assertEqual(status, 200)
        self.assertEqual(body["frame_count"], 49)
        payload = generate.call_args.args[1]
        self.assertIn("no visible motion", payload["negative_prompt"])
        self.assertEqual(payload["width"], 768)

    def test_image_conditioned_video_selects_vace_and_reports_its_profile(self):
        config = server_config.load_config(self.workspace)
        config["video"]["enabled"] = True
        server_config.atomic_write(self.workspace / "atom.json", config)
        state = server_config.load_state(self.workspace)
        state["video_profiles"] = {"wan21-vace-1.3b-q4km": {"ready": True, "components": {}}}
        server_config.save_state(self.workspace, state)
        image = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"x" * 8).decode("ascii")
        generated = {"result": {"b64_json": "encoded-video", "mime_type": "video/webm", "fps": 16, "frame_count": 49}}
        with patch.object(server_system, "image_model_catalog_paths", return_value=set()), patch.object(server_system, "video_profile_catalogued", return_value=True), patch.object(server_api.AtomHandler, "_profile_model_files", return_value={"diffusion_model": "vace/model.gguf"}), patch.object(server_api.AtomHandler, "_native_generation", return_value=generated) as generate:
            status, body = self.request("POST", "/video", json.dumps({"prompt": "A mountaineer walks into the wind.", "init_image": image, "width": 768, "height": 432, "video_frames": 49, "fps": 16, "steps": 20}))
        self.assertEqual(status, 200)
        self.assertEqual(body["profile"], "wan21-vace-1.3b-q4km")
        payload = generate.call_args.args[1]
        self.assertEqual(payload["model"]["recipe"], "wan21-vace")
        self.assertEqual(payload["init_image"], image)

    def test_video_status_separates_text_and_image_conditioned_profiles(self):
        config = server_config.load_config(self.workspace)
        config["video"]["enabled"] = True
        server_config.atomic_write(self.workspace / "atom.json", config)
        text_model = self.workspace / "t2v.gguf"
        text_model.write_bytes(b"model")
        state = server_config.load_state(self.workspace)
        state["video_profiles"] = {
            "wan21-t2v-1.3b-q4": {"ready": True, "components": {"model": str(text_model)}},
            "wan21-vace-1.3b-q4km": {"ready": True, "components": {"model": str(self.workspace / "missing.gguf")}},
        }
        server_config.save_state(self.workspace, state)
        with patch.object(server_system, "image_probe", return_value={"model_api": True, "models": ["z-image-turbo-q4"]}), patch.object(server_system, "image_model_catalog_paths", return_value={"diffusion_models/model.gguf"}), patch.object(server_system, "video_profile_catalogued", return_value=True):
            status, body = self.request("GET", "/video/status")
        self.assertEqual(status, 200)
        self.assertEqual(body["tasks"], {"text_to_video": "ready", "image_to_video": "blocked"})
        (self.workspace / "missing.gguf").write_bytes(b"model")
        with patch.object(server_system, "image_probe", return_value={"model_api": True, "models": ["z-image-turbo-q4"]}), patch.object(server_system, "image_model_catalog_paths", return_value={"diffusion_models/model.gguf"}), patch.object(server_system, "video_profile_catalogued", return_value=True):
            _, body = self.request("GET", "/video/status")
        self.assertEqual(body["tasks"]["image_to_video"], "ready")
        with patch.object(server_system, "image_probe", return_value={"model_api": False}):
            _, body = self.request("GET", "/video/status")
        self.assertEqual(body["tasks"], {"text_to_video": "blocked", "image_to_video": "blocked"})

    def test_video_generation_is_rejected_when_disabled(self):
        with patch.object(server_api.AtomHandler, "_native_generation") as generate:
            status, body = self.request("POST", "/video", json.dumps({"prompt": "A short test."}))
        self.assertEqual(status, 503)
        self.assertEqual(body["error"]["code"], "video_generation_disabled")
        generate.assert_not_called()

    def test_video_status_marks_disabled_models_without_probing_runtime(self):
        with patch.object(server_system, "image_probe", side_effect=AssertionError("disabled video must not probe runtime")):
            status, body = self.request("GET", "/video/status")
        self.assertEqual(status, 200)
        self.assertFalse(body["enabled"])
        self.assertEqual(body["tasks"], {"text_to_video": "blocked", "image_to_video": "blocked"})

    def test_an_image_that_finds_the_runtime_down_starts_it_once_and_goes_on(self):
        """The node resumed from a suspension and the image process was gone: nobody started it until a person went to the Windows host."""
        probes = iter([{"model_api": False}, {"model_api": False}, {"model_api": True, "models": ["z-image-turbo-q4"]}])
        handler = server_api.AtomHandler.__new__(server_api.AtomHandler)
        handler.server = Mock(workspace=self.workspace, config={}, image_runtime_lock=threading.Lock())
        with patch.object(server_system, "image_probe", side_effect=lambda config: next(probes)), patch.object(server_deployment, "ensure_image_runtime") as start, \
                patch.object(server_system, "image_request", return_value=(500, {})):
            with self.assertRaises(server_config.AtomError) as raised:
                handler._native_generation("img_gen", {})
        start.assert_called_once()  # it was started; the request then went on to the runtime (and the stand-in refused it)
        self.assertEqual("img_gen_failed", raised.exception.code)

    def test_an_image_runtime_that_cannot_be_started_says_why(self):
        handler = server_api.AtomHandler.__new__(server_api.AtomHandler)
        handler.server = Mock(workspace=self.workspace, config={}, image_runtime_lock=threading.Lock())
        with patch.object(server_system, "image_probe", return_value={"model_api": False}), patch.object(server_deployment, "ensure_image_runtime", side_effect=RuntimeError("sd-server.exe is not installed")):
            with self.assertRaises(server_config.AtomError) as raised:
                handler._native_generation("img_gen", {})
        self.assertEqual("image_runtime_unavailable", raised.exception.code)
        self.assertIn("could not be started", str(raised.exception))

    def test_image_request_forwards_negative_prompt_to_runtime(self):
        image = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"x" * 8).decode("ascii")
        generated = {"result": {"images": [{"b64_json": image}]}}
        with patch.object(server_api.AtomHandler, "_profile_model_files", return_value={"diffusion_model": "z-image/model.gguf"}), patch.object(server_api.AtomHandler, "_native_generation", return_value=generated) as generate:
            status, _ = self.request("POST", "/image", json.dumps({"prompt": "A cinematic mountain scene.", "width": 1024, "height": 576, "steps": 12}))
        self.assertEqual(status, 200)
        self.assertIn("text", generate.call_args.args[1]["negative_prompt"])

    def test_video_provisioning_refreshes_stable_diffusion_model_catalog(self):
        with patch.object(server_system, "image_request", return_value=(200, {"errors": []})) as request:
            server_system.refresh_image_model_catalog(server_config.load_config(self.workspace))
        request.assert_called_once_with(server_config.load_config(self.workspace), "POST", "/sdcpp/v1/models/refresh", {})

    def test_video_provisioning_fails_if_catalog_refresh_fails(self):
        with patch.object(server_system, "image_request", return_value=(404, {"error": "not found"})):
            with self.assertRaisesRegex(server_config.AtomError, "could not refresh its model catalog"):
                server_system.refresh_image_model_catalog(server_config.load_config(self.workspace))

    def test_video_readiness_requires_every_profile_file_in_runtime_catalog(self):
        config = server_config.load_config(self.workspace)
        profile = config["video"]["profiles"]["wan21-vace-1.3b-q4km"]
        paths = {definition["destination"].removeprefix("models/") for definition in profile["components"].values()}
        self.assertTrue(server_system.video_profile_catalogued(config, "wan21-vace-1.3b-q4km", paths))
        paths.remove(next(iter(paths)))
        self.assertFalse(server_system.video_profile_catalogued(config, "wan21-vace-1.3b-q4km", paths))
        self.assertFalse(server_system.video_profile_catalogued(config, "wan21-vace-1.3b-q4km", None))

    def test_video_stack_is_skipped_when_generation_is_disabled(self):
        config = server_config.load_config(self.workspace)
        self.assertFalse(config["video"]["enabled"])
        manager = server_deployment.DeploymentManager(self.workspace, config)
        with patch.object(manager, "deploy_video_profile", side_effect=AssertionError("disabled video must not download")):
            self.assertEqual({}, manager.deploy_video_stack())
        state = server_config.load_state(self.workspace)
        self.assertEqual({}, state["video_profiles"])
        self.assertTrue(state["video_profile"]["disabled"])

    def test_deployment_target_validation_and_job_transition(self):
        self.assertEqual(self.request("POST", "/deploy", b'{"type":"model","target":"unknown"}')[0], 400)
        manager = server_deployment.DeploymentManager(self.workspace, server_config.load_config(self.workspace))
        state = server_config.load_state(self.workspace)
        state["jobs"]["deploy-test"] = {"id": "deploy-test", "status": "pending"}
        server_config.save_state(self.workspace, state)
        manager._update("deploy-test", status="running")
        self.assertEqual(server_config.load_state(self.workspace)["jobs"]["deploy-test"]["status"], "running")
        manager._update("deploy-test", status="completed")
        self.assertEqual(server_config.load_state(self.workspace)["jobs"]["deploy-test"]["status"], "completed")

    def test_checksum_and_unsafe_archive(self):
        file_path = self.workspace / "file"
        file_path.write_bytes(b"atom")
        good = hashlib.sha256(b"atom").hexdigest()
        self.assertTrue(server_system.verify_checksum(file_path, good))
        self.assertFalse(server_system.verify_checksum(file_path, "0" * 64))
        archive = self.workspace / "unsafe.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("../outside.txt", "bad")
        self.assertFalse(server_system.safe_extract_zip(archive, self.workspace / "out"))

    def test_image_runtime_installs_cuda_companion_dlls(self):
        runtime_dir = self.workspace / "runtimes" / "sd-test"
        runtime_dir.mkdir(parents=True)
        (runtime_dir / "sd-server.exe").write_bytes(b"server")
        definition = {
            "version": "sd-test",
            "companions": [{"destination": "runtimes/cudart.zip", "required_files": ["cublas64_12.dll", "cublasLt64_12.dll", "cudart64_12.dll"]}],
        }
        manager = server_deployment.DeploymentManager(self.workspace, server_config.load_config(self.workspace))

        def download(companion, destination):
            destination.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(destination, "w") as archive:
                for name in companion["required_files"]:
                    archive.writestr(name, b"dll")
            return destination

        with patch.object(manager, "_download", side_effect=download) as fetch:
            executable = manager._download_image_runtime(definition)
        self.assertEqual(executable, runtime_dir / "sd-server.exe")
        self.assertEqual(fetch.call_count, 1)
        for name in definition["companions"][0]["required_files"]:
            self.assertTrue((runtime_dir / name).is_file())

    def test_existing_llama_runtime_installs_missing_cuda_companion_dlls(self):
        config = server_config.load_config(self.workspace)
        runtime_dir = self.workspace / "runtimes" / config["deployments"]["runtimes"]["llama.cpp"]["version"]
        runtime_dir.mkdir(parents=True)
        executable = runtime_dir / "llama-server.exe"
        executable.write_bytes(b"server")
        definition = config["deployments"]["runtimes"]["llama.cpp"]
        definition["companions"][0]["size"] = 0
        definition["companions"][0]["expanded_size"] = 0
        manager = server_deployment.DeploymentManager(self.workspace, server_config.load_config(self.workspace))

        def download(companion, destination):
            destination.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(destination, "w") as archive:
                for name in companion["required_files"]:
                    archive.writestr(name, b"dll")
            return destination

        with patch.object(manager, "_download", side_effect=download) as fetch:
            manager._install_runtime_companions(definition, executable)
        fetch.assert_called_once()
        self.assertTrue(all((runtime_dir / name).is_file() for name in definition["companions"][0]["required_files"]))

    def test_cuda_runtime_pin_does_not_reuse_legacy_llama_directory(self):
        config = server_config.load_config(self.workspace)
        legacy = self.workspace / "runtimes" / "b12835" / "llama-server.exe"
        pinned = self.workspace / "runtimes" / config["deployments"]["runtimes"]["llama.cpp"]["version"] / "llama-server.exe"
        legacy.parent.mkdir(parents=True)
        pinned.parent.mkdir(parents=True)
        legacy.write_bytes(b"legacy")
        pinned.write_bytes(b"cuda")
        self.assertEqual(server_system.find_llama_server(config, self.workspace), str(pinned))

    def test_text_acceleration_requires_current_cuda_layer_offload_evidence(self):
        log_path = self.workspace / "logs" / "llama-server.log"
        log_path.write_text("old run: offloaded 33/33 layers to GPU\n", encoding="utf-8")
        offset = log_path.stat().st_size
        with log_path.open("ab") as log:
            log.write(b"ggml_cuda_init: found 1 CUDA devices\n  Device 0: NVIDIA GeForce RTX 5060 Laptop GPU, compute capability 12.0\noffloaded 33/33 layers to GPU\n")
        state = server_config.load_state(self.workspace)
        state["runtime_process"] = {"pid": 12, "model": "lfm3-1.7b", "log_offset": offset}
        server_config.save_state(self.workspace, state)
        result = server_system.llama_acceleration_status(server_config.load_config(self.workspace), self.workspace)
        self.assertEqual(result["status"], "gpu")
        self.assertEqual(result["offloaded_layers"], "33/33")

    def test_text_acceleration_does_not_trust_old_gpu_log_entries(self):
        log_path = self.workspace / "logs" / "llama-server.log"
        log_path.write_text("ggml_cuda_init: found 1 CUDA devices\noffloaded 33/33 layers to GPU\n", encoding="utf-8")
        state = server_config.load_state(self.workspace)
        state["runtime_process"] = {"pid": 12, "model": "lfm3-1.7b", "log_offset": log_path.stat().st_size}
        server_config.save_state(self.workspace, state)
        with patch.object(server_system, "nvidia_info", return_value={"available": True, "name": "NVIDIA GeForce RTX 5060 Laptop GPU"}):
            result = server_system.llama_acceleration_status(server_config.load_config(self.workspace), self.workspace)
        self.assertEqual(result["status"], "unknown")

    def test_process_ownership_requires_matching_command(self):
        record = {"pid": 77, "marker": "atom.py serve"}
        with patch.object(server_processes, "pid_alive", return_value=True), patch.object(server_processes, "command_line", return_value="python atom.py serve"):
            self.assertTrue(server_processes.is_owned_process(record, 77))
        with patch.object(server_processes, "pid_alive", return_value=True), patch.object(server_processes, "command_line", return_value="unrelated.exe"):
            self.assertFalse(server_processes.is_owned_process(record, 77))

    def test_windows_pid_check_distinguishes_exited_and_live_handles(self):
        class ApiFunction:
            def __init__(self, result):
                self.result = result
            def __call__(self, *args):
                return self.result

        class Kernel32:
            def __init__(self, wait_result):
                self.OpenProcess = ApiFunction(123)
                self.WaitForSingleObject = ApiFunction(wait_result)
                self.CloseHandle = ApiFunction(True)

        self.assertFalse(server_processes._windows_pid_alive(77, Kernel32(0), lambda: 0))
        self.assertTrue(server_processes._windows_pid_alive(77, Kernel32(258), lambda: 0))

        class MissingKernel32:
            OpenProcess = ApiFunction(0)

        self.assertFalse(server_processes._windows_pid_alive(77, MissingKernel32(), lambda: 87))
        self.assertTrue(server_processes._windows_pid_alive(77, MissingKernel32(), lambda: 5))

    def test_windows_force_stop_rechecks_marker_while_handle_is_open(self):
        class ApiFunction:
            def __init__(self, result):
                self.result = result
                self.calls = 0
            def __call__(self, *args):
                self.calls += 1
                return self.result

        class Kernel32:
            def __init__(self):
                self.OpenProcess = ApiFunction(123)
                self.TerminateProcess = ApiFunction(True)
                self.WaitForSingleObject = ApiFunction(0)
                self.CloseHandle = ApiFunction(True)

        kernel = Kernel32()
        with patch.object(ctypes, "WinDLL", return_value=kernel, create=True), patch.object(server_processes, "command_line", return_value="node.exe -- atom-hyperframes-owned"):
            self.assertEqual(server_processes._windows_terminate_pid(77, "atom-hyperframes-owned"), (True, None))
        self.assertEqual(kernel.TerminateProcess.calls, 1)

        kernel = Kernel32()
        with patch.object(ctypes, "WinDLL", return_value=kernel, create=True), patch.object(server_processes, "command_line", return_value="node.exe -- unrelated-script"):
            stopped, error = server_processes._windows_terminate_pid(77, "atom-hyperframes-owned")
        self.assertFalse(stopped)
        self.assertIn("marker could not be verified", error)
        self.assertEqual(kernel.TerminateProcess.calls, 0)

    def test_process_ownership_uses_executable_identity(self):
        record = {"pid": 77, "marker": "llama-server.exe", "executable": r"C:\\Atom\\llama-server.exe"}
        with patch.object(server_processes, "pid_alive", return_value=True), patch.object(server_processes, "command_line", return_value=None), patch.object(server_processes, "process_executable", return_value=r"C:\\Atom\\llama-server.exe"):
            self.assertTrue(server_processes.is_owned_process(record, 77))

    def test_process_marker_mismatch_rejects_same_executable(self):
        record = {"pid": 77, "marker": "atom-hyperframes-expected", "executable": r"C:\\Atom\\node.exe"}
        with patch.object(server_processes, "pid_alive", return_value=True), patch.object(server_processes, "command_line", return_value='"C:\\Atom\\node.exe" other-script.mjs'), patch.object(server_processes, "process_executable", return_value=r"C:\\Atom\\node.exe"):
            self.assertFalse(server_processes.is_owned_process(record, 77))

    def test_process_ownership_uses_registered_runtime_for_legacy_record(self):
        record = {"pid": 77, "marker": "llama-server.exe"}
        with patch.object(server_processes, "pid_alive", return_value=True), patch.object(server_processes, "command_line", return_value=None), patch.object(server_processes, "process_executable", return_value=r"C:\\Atom\\llama-server.exe"):
            self.assertTrue(server_processes.is_owned_process(record, 77, r"C:\\Atom\\llama-server.exe"))

    def test_runtime_start_keeps_readiness_error_when_cleanup_fails(self):
        state = server_config.load_state(self.workspace)
        state["models"]["lfm3-1.7b"] = {"path": str(self.workspace / "model.gguf"), "managed": True}
        (self.workspace / "model.gguf").write_bytes(b"model")
        server_config.save_state(self.workspace, state)

        class Process:
            pid = 77
            def poll(self): return None

        unavailable = {"endpoint": "127.0.0.1:8080", "port_open": False, "health": False, "models": False, "model_ids": [], "error": "connection refused"}
        with patch.object(server_system, "find_llama_server", return_value=r"C:\\Atom\\llama-server.exe"), patch.object(server_system, "runtime_help_text", return_value="--fit --fit-target --ctx-size --parallel --flash-attn --cache-type-k --cache-type-v -lv"), patch.object(server_system, "nvidia_info", return_value={"available": False}), patch.object(subprocess, "Popen", return_value=Process()), patch.object(server_system, "runtime_probe", return_value=unavailable), patch.object(time, "monotonic", side_effect=[0, 0, 91]), patch.object(server_deployment, "stop_managed_runtime", side_effect=server_config.AtomError("Cannot verify runtime process ownership")):
            with self.assertRaisesRegex(server_config.AtomError, "did not become ready"):
                server_deployment.start_managed_runtime(self.workspace, server_config.load_config(self.workspace), "lfm3-1.7b")

    def test_runtime_start_reuses_healthy_runtime_for_same_model(self):
        state = server_config.load_state(self.workspace)
        state["runtime_process"] = {"pid": 77, "marker": "llama-server.exe", "model": "lfm3-1.7b"}
        server_config.save_state(self.workspace, state)
        probe = {"endpoint": "127.0.0.1:8080", "port_open": True, "health": True, "models": True, "model_ids": ["lfm3-1.7b"], "error": None}
        with patch.object(server_processes, "pid_alive", return_value=True), patch.object(server_system, "runtime_probe", return_value=probe), patch.object(subprocess, "Popen") as popen:
            runtime = server_deployment.start_managed_runtime(self.workspace, server_config.load_config(self.workspace), "lfm3-1.7b")
        self.assertEqual(runtime["pid"], 77)
        popen.assert_not_called()

    def test_runtime_reuses_healthy_endpoint_before_process_ownership(self):
        state = server_config.load_state(self.workspace)
        state["runtime_process"] = {"pid": 77, "marker": "llama-server.exe", "model": "lfm3-1.7b"}
        server_config.save_state(self.workspace, state)
        probe = {"endpoint": "127.0.0.1:8080", "port_open": True, "health": True, "models": True, "model_ids": ["lfm3-1.7b"], "error": None}
        with patch.object(server_processes, "pid_alive", return_value=True), patch.object(server_system, "runtime_probe", return_value=probe), patch.object(server_deployment, "stop_managed_runtime") as stop:
            runtime = server_deployment.start_managed_runtime(self.workspace, server_config.load_config(self.workspace), "lfm3-1.7b")
        self.assertTrue(runtime["reused"])
        stop.assert_not_called()

    def test_runtime_start_restarts_unhealthy_managed_runtime_for_same_model(self):
        model = self.workspace / "model.gguf"
        model.write_bytes(b"model")
        state = server_config.load_state(self.workspace)
        state["models"]["lfm3-1.7b"] = {"path": str(model), "managed": True}
        state["runtime_process"] = {"pid": 77, "marker": "llama-server.exe", "model": "lfm3-1.7b"}
        server_config.save_state(self.workspace, state)

        class Process:
            pid = 78
            def poll(self): return None

        unavailable = {"endpoint": "127.0.0.1:8080", "port_open": False, "health": False, "models": False, "model_ids": [], "error": "connection refused"}
        ready = {"endpoint": "127.0.0.1:8080", "port_open": True, "health": True, "models": True, "model_ids": ["lfm3-1.7b"], "error": None}
        with patch.object(server_processes, "pid_alive", return_value=True), patch.object(server_system, "runtime_probe", side_effect=[unavailable, ready]), patch.object(server_system, "find_llama_server", return_value=r"C:\\Atom\\llama-server.exe"), patch.object(server_system, "runtime_help_text", return_value="--fit --fit-target --ctx-size --parallel --flash-attn --cache-type-k --cache-type-v -lv"), patch.object(server_deployment, "stop_managed_runtime") as stop, patch.object(server_system, "nvidia_info", return_value={"available": False}), patch.object(subprocess, "Popen", return_value=Process()) as popen:
            runtime = server_deployment.start_managed_runtime(self.workspace, server_config.load_config(self.workspace), "lfm3-1.7b")
        stop.assert_not_called()
        popen.assert_called_once()
        self.assertEqual(runtime["pid"], 78)

    def test_status_reports_a_concise_capability_summary(self):
        config = server_config.load_config(self.workspace)
        config["video"]["enabled"] = True
        server_config.atomic_write(self.workspace / "atom.json", config)
        probe = {"endpoint": "127.0.0.1:8080", "port_open": True, "health": True, "models": True, "model_ids": ["lfm3-1.7b"], "error": None}
        image = {"port_open": True, "model_api": True, "models": True}
        state = server_config.load_state(self.workspace)
        state["video_profile"] = {"ready": True, "components": {}}
        state["video_profiles"] = {"wan21-vace-1.3b-q4km": {"ready": True, "components": {}}}
        state["bootstrap"] = {"status": "ready"}
        server_config.save_state(self.workspace, state)
        output = io.StringIO()
        with patch.object(server_status, "server_running", return_value=True), patch.object(server_system, "runtime_probe", return_value=probe), patch.object(server_system, "image_probe", return_value=image), patch.object(server_system, "image_model_catalog_paths", return_value={"diffusion_models/model.gguf"}), patch.object(server_system, "video_profile_catalogued", return_value=True), patch.object(server_status, "mac_connection_urls", return_value=["http://192.168.1.50:9077"]), redirect_stdout(output):
            self.assertEqual(server_cli.cli_status(self.workspace), 0)
        status = json.loads(output.getvalue())
        self.assertEqual(status["server"], {"status": "running", "version": server_config.SERVER_VERSION, "address": "http://192.168.1.50:9077"})
        self.assertEqual(status["capabilities"], {"text": "ready", "code": "ready", "decision": "ready", "extraction": "ready", "image": "ready", "video": "ready", "text_to_video": "ready", "image_to_video": "ready", "voice": "blocked", "transcription": "blocked"})
        self.assertEqual(status["inference"]["text_acceleration"]["status"], "unknown")

    def test_a_text_runtime_that_an_image_released_is_idle_and_not_blocked(self):
        stopped = {"endpoint": "127.0.0.1:8080", "port_open": False, "health": False, "models": False, "model_ids": [], "error": "connection refused"}
        image = {"port_open": True, "model_api": True, "models": True}
        state = server_config.load_state(self.workspace)
        state["bootstrap"] = {"status": "ready"}
        server_config.save_state(self.workspace, state)
        with patch.object(server_system, "runtime_probe", return_value=stopped), patch.object(server_system, "image_probe", return_value=image), patch.object(server_system, "image_model_catalog_paths", return_value=set()), patch.object(server_status, "server_running", return_value=True):
            report = server_status.node_status(self.workspace, server_config.load_config(self.workspace))
        capabilities = report["capabilities"]
        for name in ("text", "code", "decision", "extraction"):
            self.assertEqual("idle", capabilities[name], name)
        self.assertEqual("ready", capabilities["image"])
        # a setup that is not done, or that failed, is still blocked
        for bootstrap, expected in (({"status": "not_started"}, "stopped"), ({"status": "failed", "detail": "x"}, "failed")):
            self.assertEqual(expected, server_status.status_entry(False, bootstrap, "d", on_demand=True)["status"])

    def test_ready_counts_an_idle_capability_and_lists_it(self):
        state = server_config.load_state(self.workspace)
        state["bootstrap"] = {"status": "ready"}
        server_config.save_state(self.workspace, state)
        report = {"capabilities": {"text": "idle", "image": "ready", "video": "blocked"}}
        with patch.object(server_status, "node_status", return_value=report):
            status, _response, body = self.raw("GET", "/ready")
        answer = json.loads(body)
        self.assertEqual((200, True), (status, answer["ready"]))
        self.assertEqual((["image"], ["text"]), (answer["capabilities_ready"], answer["capabilities_idle"]))

    def test_status_blocks_capabilities_after_bootstrap_failure(self):
        state = server_config.load_state(self.workspace)
        state["bootstrap"] = {"status": "failed", "detail": "Managed llama-server did not become ready", "log": "logs/bootstrap.log"}
        server_config.save_state(self.workspace, state)
        stopped = {"port_open": False, "health": False, "models": False, "model_ids": [], "error": "connection refused"}
        image = {"port_open": False, "model_api": False, "models": False}
        output = io.StringIO()
        with patch.object(server_status, "server_running", return_value=True), patch.object(server_system, "runtime_probe", return_value=stopped), patch.object(server_system, "image_probe", return_value=image), patch.object(server_status, "mac_connection_urls", return_value=[]), redirect_stdout(output):
            self.assertEqual(server_cli.cli_status(self.workspace), 0)
        status = json.loads(output.getvalue())
        self.assertEqual(status["server"], {"status": "running", "version": server_config.SERVER_VERSION, "address": None})
        self.assertEqual(status["capabilities"], {"text": "blocked", "code": "blocked", "decision": "blocked", "extraction": "blocked", "image": "blocked", "video": "blocked", "text_to_video": "blocked", "image_to_video": "blocked", "voice": "blocked", "transcription": "blocked"})
        self.assertEqual(status["inference"]["text_acceleration"]["status"], "unknown")

    def test_load_config_falls_back_when_a_saved_profile_is_not_registered(self):
        config = server_config.load_config(self.workspace)
        config["image"] = {"default_profile": "removed-profile", "endpoint": "http://127.0.0.1:7861", "profiles": {}}
        server_config.atomic_write(self.workspace / "atom.json", config)
        loaded = server_config.load_config(self.workspace)
        self.assertEqual(loaded["image"]["default_profile"], "z-image-turbo-q4")
        self.assertIn("z-image-turbo-q4", loaded["image"]["profiles"])

    def test_version_reports_the_node_version(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(server_cli.main(["--workspace", str(self.workspace), "version"]), 0)
        self.assertEqual(output.getvalue().strip(), f"atom-server {server_config.SERVER_VERSION}")

    def test_version_flag_reports_the_node_version(self):
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as result:
            server_cli.main(["--version"])
        self.assertEqual(result.exception.code, 0)
        self.assertEqual(output.getvalue().strip(), f"atom-server {server_config.SERVER_VERSION}")

    def test_stop_removes_a_stale_server_record(self):
        state = server_config.load_state(self.workspace)
        state["server"] = {"pid": 999, "marker": "atom-server-stale"}
        server_config.save_state(self.workspace, state)
        output = io.StringIO()
        with patch.object(server_processes, "pid_alive", return_value=False), redirect_stdout(output):
            self.assertEqual(server_cli.cli_stop(self.workspace), 0)
        self.assertIsNone(server_config.load_state(self.workspace)["server"])
        self.assertEqual(output.getvalue().strip(), "Atom was not running. Removed stale state.")

    def test_start_launches_background_preparation_when_model_is_installed(self):
        class Process:
            pid = 77
            def poll(self): return None

        output = io.StringIO()
        with patch.object(server_status, "server_running", side_effect=[False, True, True]), patch.object(subprocess, "Popen", return_value=Process()) as popen, patch.object(server_status, "mac_connection_urls", return_value=["http://192.168.1.50:9077"]), redirect_stdout(output):
            self.assertEqual(server_cli.cli_start(self.workspace), 0)
        self.assertEqual(popen.call_count, 2)
        lines = output.getvalue().splitlines()
        self.assertEqual(lines[0], "Windows server IP: 192.168.1.50")
        self.assertRegex(lines[1], r"^Pairing code: \d{4} \(expires in 10 minutes\)$")
        bootstrap = server_config.load_state(self.workspace)["bootstrap"]
        self.assertEqual(bootstrap["status"], "starting")
        self.assertEqual(bootstrap["pid"], 77)

    def test_the_installer_downloads_one_release_asset_and_checks_its_checksum(self):
        root = Path(__file__).resolve().parents[1]
        installer = (root / "install.ps1").read_text()
        hyperframes_package = json.loads((root / "hyperframes" / "package.json").read_text())
        hyperframes_lock = json.loads((root / "hyperframes" / "package-lock.json").read_text())
        hyperframes_config = json.loads((root / "src" / "atom_server" / "atom.json").read_text())["hyperframes"]
        self.assertIn('"User"', installer)
        self.assertIn("https://github.com/glyfo/atom-server/releases/download", installer)
        self.assertIn('[string]$Version = "latest"', installer)
        self.assertIn('https://github.com/glyfo/atom-server/releases/latest', installer)
        self.assertIn("BaseResponse.ResponseUri", installer)
        self.assertIn("BaseResponse.RequestMessage.RequestUri", installer)
        self.assertNotIn("api.github.com", installer)
        self.assertIn("[switch]$NoStart", installer)
        self.assertIn("& $launcher start", installer)
        self.assertIn("atom-server-$Version.zip.sha256", installer)
        self.assertIn("does not match its SHA-256", installer)
        self.assertIn("-OutFile $releaseSumsFile", installer)
        self.assertNotIn("(Invoke-WebRequest -UseBasicParsing -Uri \"$Repository/$Version/atom-server-$Version.zip.sha256\").Content", installer)
        self.assertNotIn("raw.githubusercontent.com", installer)
        self.assertIn("function Clear-StaleAtomServerRecord", installer)
        self.assertIn("function Stop-AtomServices", installer)
        self.assertIn("if (-not (Test-Path $config))", installer)
        self.assertIn("$registryValue.port = 9077", installer)
        self.assertIn('Join-Path $releaseRoot "atom_server"', installer)
        self.assertIn("-m atom_server", installer)
        self.assertIn("PYTHONPATH=$workspace;", installer)
        self.assertNotIn("browserManagerSource", installer)
        self.assertIn("--force_high_performance_gpu", installer)
        self.assertIn("did not verify NVIDIA WebGL", installer)
        self.assertIn("PRODUCER_HEADLESS_SHELL_PATH=$hyperframesHeadlessShell", installer)
        self.assertIn("GpuPreference=2;", installer)
        self.assertIn("hyperframes browser path", installer)
        self.assertIn("Get-ItemPropertyValue -Path $preferenceKey -Name $hyperframesHeadlessShell", installer)
        self.assertIn('$graphicsBrowsers = Join-Path $workspace "browsers\\playwright"', installer)
        self.assertIn('$hyperframesCache = Join-Path $workspace "browsers\\hyperframes"', installer)
        self.assertNotIn('Join-Path $env:USERPROFILE ".cache\\hyperframes"', installer)
        self.assertIn('Write-Host "Installing Atom Server $displayVersion"', installer)
        self.assertIn('for ($attempt = 1; $attempt -le 2160; $attempt++)', installer)
        self.assertIn('full runtime/model preparation exceeded 180 minutes', installer)
        self.assertIn('HyperFrames WebGL is using $($probeResult.renderer)', installer)
        self.assertIn('$freshPairing = & $launcher pair', installer)
        self.assertNotIn("$installedStatus.services.hyperframes", installer)
        self.assertNotIn("& $launcher stop | Out-Null", installer)
        self.assertIn("is staged without starting", installer)
        self.assertIn("premium-effects", installer)
        self.assertIn("autobuild-2026-12-25-12-42/ffmpeg-N-130772-g8f210b5753-win64-lgpl.zip", installer)
        self.assertIn("b4dccdfcd207271858b0362191e8c17f19e3490c07c3d7668dc041f11f8f4de8", installer)
        self.assertNotIn("autobuild-2026-12-04-12-45", installer)
        self.assertNotIn("Select-Object -First 1", installer)
        for package in ("@hyperframes/producer", "@hyperframes/engine", "hyperframes"):
            self.assertEqual(hyperframes_package["dependencies"][package], hyperframes_config["version"])
            self.assertEqual(hyperframes_lock["packages"][""]["dependencies"][package], hyperframes_config["version"])
        for name in ("__init__.py", "__main__.py", "atom.json"):
            self.assertTrue((root / "src" / "atom_server" / name).is_file(), name)
        for name in ("package.json", "package-lock.json", "server.mjs"):
            self.assertTrue((root / "hyperframes" / name).is_file(), name)

    def test_hyperframes_gpu_diagnostic_is_read_only_and_reports_the_exact_browser(self):
        root = Path(__file__).resolve().parents[1]
        diagnostic = (root / "scripts" / "diagnose-hyperframes-gpu.ps1").read_text()
        self.assertIn("browsers\\hyperframes", diagnostic)
        self.assertIn("chrome-headless-shell.exe", diagnostic)
        self.assertIn("WEBGL_debug_renderer_info", diagnostic)
        self.assertIn("--use-angle=d3d11", diagnostic)
        self.assertIn("Atom HyperFrames GPU validator v$ValidatorVersion", diagnostic)
        self.assertNotIn(".Substring(", diagnostic)
        self.assertNotIn("try {", diagnostic)
        self.assertNotIn("GPU validator failed at line", diagnostic)
        self.assertNotIn("\ntry {\n    if ($env:OS", diagnostic)
        self.assertNotIn("hyperframes browser path", diagnostic)
        self.assertNotIn("New-ItemProperty", diagnostic)

    def test_installer_handles_an_empty_hyperframes_browser_path(self):
        root = Path(__file__).resolve().parents[1]
        installer = (root / "install.ps1").read_text()
        self.assertIn("$hyperframesBrowserPathOutput", installer)
        self.assertIn("if ($null -eq $hyperframesBrowserPathOutput)", installer)
        self.assertNotIn("Select-Object -Last 1) -as [string]).Trim()", installer)

    def test_llama_tuning_only_uses_flags_supported_by_pinned_help(self):
        profile = {"context_size": 8192, "parallel": 1, "flash_attention": "on", "cache_type_k": "q8_0", "cache_type_v": "q8_0", "mmproj_offload": False}
        help_text = "--ctx-size --parallel --flash-attn --cache-type-k --cache-type-v --fit --fit-target --no-mmproj-offload -lv"
        args, evidence = server_system.llama_tuning_args(profile, help_text, True, 2304)
        self.assertEqual(args, ["--ctx-size", "8192", "--parallel", "1", "--flash-attn", "on", "--cache-type-k", "q8_0", "--cache-type-v", "q8_0", "--no-mmproj-offload", "--fit", "on", "--fit-target", "2304", "-lv", "4"])
        self.assertEqual(evidence["applied"]["fit_target_mb"], 2304)
        self.assertEqual(evidence["unsupported"], [])

    def test_llama_uses_cpu_fallback_when_fit_target_is_not_supported(self):
        args, evidence = server_system.llama_tuning_args({}, "--fit --n-gpu-layers", True, 2304)
        self.assertEqual(args, ["--n-gpu-layers", "0"])
        self.assertIn("fit_target_mb", evidence["unsupported"])

    def test_image_generation_releases_managed_text_memory_and_uses_image_threshold(self):
        handler = Mock()
        handler.server.workspace = self.workspace
        handler.server.config = {"gpu": {"minimum_free_memory_mb": 1280}, "image": {"default_profile": "z-image-turbo-q4"}}
        handler._profile_model_files.return_value = {"diffusion_model": "model.gguf"}
        encoded = "iVBORw0KGgo="
        handler._native_generation.return_value = {"result": {"images": [{"b64_json": encoded, "source": {"seed": 431}}]}, "_atom_gpu_metrics": {"samples": 3}}
        with patch.object(server_deployment, "release_managed_text_runtime_for_image", return_value={"stopped": True, "elapsed_ms": 80, "gpu_free_memory_mb": 4000}) as release, patch.object(server_system, "nvidia_info", return_value={"available": True, "memory_free_mb": 1400}):
            response = server_api.AtomHandler._generate_image(handler, {"prompt": "Vineyard at sunrise", "width": 512, "height": 512, "steps": 8, "seed": 431})
        release.assert_called_once_with(self.workspace)
        self.assertEqual(response["resolved_seed"], 431)
        self.assertEqual(response["resource_policy"]["minimum_free_memory_mb"], 1280)
        self.assertEqual(handler._native_generation.call_args.args[1]["seed"], 431)

    def test_image_seed_is_range_checked(self):
        handler = Mock()
        handler.server.workspace = self.workspace
        handler.server.config = {"gpu": {"minimum_free_memory_mb": 1280}, "image": {"default_profile": "z-image-turbo-q4"}}
        with self.assertRaises(server_config.AtomError):
            server_api.AtomHandler._generate_image(handler, {"prompt": "test", "seed": 4294967296})

    def test_image_runtime_release_stops_only_atom_managed_llama(self):
        state = server_config.load_state(self.workspace)
        state["runtime_process"] = {"pid": 77, "managed": True, "model": "lfm3-1.7b"}
        server_config.save_state(self.workspace, state)
        with patch.object(server_processes, "pid_alive", side_effect=[True, False, False]), patch.object(server_deployment, "stop_managed_runtime") as stop, patch.object(server_system, "nvidia_info", return_value={"memory_free_mb": 4000}):
            result = server_deployment.release_managed_text_runtime_for_image(self.workspace)
        stop.assert_called_once_with(self.workspace)
        self.assertTrue(result["stopped"])
        self.assertEqual(result["gpu_free_memory_mb"], 4000)

    def test_image_runtime_release_leaves_unmanaged_process_alone(self):
        state = server_config.load_state(self.workspace)
        state["runtime_process"] = {"pid": 77, "managed": False, "model": "external"}
        server_config.save_state(self.workspace, state)
        with patch.object(server_deployment, "stop_managed_runtime") as stop:
            result = server_deployment.release_managed_text_runtime_for_image(self.workspace)
        stop.assert_not_called()
        self.assertEqual(result["reason"], "runtime_not_managed")

    def test_image_runtime_enables_only_memory_flags_reported_by_pinned_help(self):
        executable = self.workspace / "sd-server.exe"
        executable.write_bytes(b"runtime")
        state = server_config.load_state(self.workspace)
        state["image_runtime"] = {"executable": str(executable)}
        server_config.save_state(self.workspace, state)
        config = server_config.load_config(self.workspace)
        config["gpu"]["enabled"] = True
        unavailable = {"endpoint": "127.0.0.1:7861", "port_open": False, "model_api": False, "models": [], "error": "connection refused"}
        ready = {"endpoint": "127.0.0.1:7861", "port_open": True, "model_api": True, "models": ["z-image-turbo-q4"], "error": None}

        class Process:
            pid = 88
            def poll(self): return None

        components = {"diffusion_model": self.workspace / "diffusion.gguf", "vae": self.workspace / "vae.safetensors", "llm": self.workspace / "encoder.gguf"}
        with patch.object(server_system, "runtime_help_text", return_value="--max-vram --vae-tiling"), patch.object(server_system, "image_probe", side_effect=[unavailable, ready]), patch.object(subprocess, "Popen", return_value=Process()) as popen:
            result = server_system.start_image_runtime(self.workspace, config, components)
        command = popen.call_args.args[0]
        self.assertIn("--max-vram", command)
        self.assertIn("0", command)
        self.assertIn("--vae-tiling", command)
        self.assertTrue(result["vae_tiling_available"])
        self.assertIn("startup_elapsed_ms", result)

    def test_image_runtime_skips_unavailable_optional_memory_flags(self):
        executable = self.workspace / "sd-server.exe"
        executable.write_bytes(b"runtime")
        state = server_config.load_state(self.workspace)
        state["image_runtime"] = {"executable": str(executable)}
        server_config.save_state(self.workspace, state)
        config = server_config.load_config(self.workspace)
        unavailable = {"endpoint": "127.0.0.1:7861", "port_open": False, "model_api": False, "models": [], "error": "connection refused"}
        ready = {"endpoint": "127.0.0.1:7861", "port_open": True, "model_api": True, "models": ["z-image-turbo-q4"], "error": None}

        class Process:
            pid = 89
            def poll(self): return None

        with patch.object(server_system, "runtime_help_text", return_value="--offload-to-cpu"), patch.object(server_system, "image_probe", side_effect=[unavailable, ready]), patch.object(subprocess, "Popen", return_value=Process()) as popen:
            result = server_system.start_image_runtime(self.workspace, config, {"diffusion_model": self.workspace / "diffusion.gguf", "vae": self.workspace / "vae.safetensors", "llm": self.workspace / "encoder.gguf"})
        command = popen.call_args.args[0]
        self.assertNotIn("--max-vram", command)
        self.assertNotIn("--vae-tiling", command)
        self.assertFalse(result["vae_tiling_available"])

    def test_gpu_telemetry_aggregates_device_and_per_process_peaks(self):
        samples = [
            {"name": "RTX", "memory_used_mb": 3000, "memory_free_mb": 5000, "utilization_gpu_percent": 20, "process_attribution": "pid_match", "processes": [{"pid": 4, "name": "llama", "memory_used_mb": 1200, "atom": {"atom_service": "llama-server"}}]},
            {"name": "RTX", "memory_used_mb": 5000, "memory_free_mb": 3000, "utilization_gpu_percent": 90, "process_attribution": "pid_match", "processes": [{"pid": 4, "name": "llama", "memory_used_mb": 2100, "atom": {"atom_service": "llama-server"}}]},
        ]
        summary = server_system.summarize_gpu_samples(samples)
        self.assertEqual(summary["peak_memory_used_mb"], 5000)
        self.assertEqual(summary["min_memory_free_mb"], 3000)
        self.assertEqual(summary["peak_utilization_gpu_percent"], 90)
        self.assertEqual(summary["processes"][0]["peak_memory_used_mb"], 2100)

    def test_gpu_admission_gives_queued_image_priority(self):
        import time
        gate = server_api.GpuAdmissionGate()
        first_background_entered = threading.Event()
        release_first_background = threading.Event()
        image_entered = threading.Event()
        release_image = threading.Event()
        later_background_entered = threading.Event()

        def first_background():
            with gate.background():
                first_background_entered.set()
                release_first_background.wait(2)

        def image():
            with gate.image():
                image_entered.set()
                release_image.wait(2)

        def later_background():
            with gate.background():
                later_background_entered.set()

        first = threading.Thread(target=first_background)
        first.start()
        self.assertTrue(first_background_entered.wait(1))
        image_thread = threading.Thread(target=image)
        image_thread.start()
        deadline = time.monotonic() + 1
        while gate.status()["queued_images"] != 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        later = threading.Thread(target=later_background)
        later.start()
        release_first_background.set()
        self.assertTrue(image_entered.wait(1))
        self.assertFalse(later_background_entered.is_set())
        release_image.set()
        self.assertTrue(later_background_entered.wait(1))
        for thread in (first, image_thread, later):
            thread.join(1)
            self.assertFalse(thread.is_alive())




if __name__ == "__main__":
    unittest.main()
