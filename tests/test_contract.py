"""The server side of the contract (contract/atom-server-api.v1.json). The client repository checks the other side against the same document."""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import test_atom as base

CONTRACT = json.loads((Path(__file__).resolve().parents[1] / "contract" / "atom-server-api.v1.json").read_text(encoding="utf-8"))
ENDPOINTS = {item["id"]: item for item in CONTRACT["endpoints"]}


def pattern(path: str) -> re.Pattern[str]:
    return re.compile("^" + re.sub(r"\{[a-z]+\}", "[^/]+", path) + "$")


class ServerContract(unittest.TestCase):
    setUp, tearDown, start_server, raw, wait_for_job, png, generated = (getattr(base.AtomTestCase, name) for name in ("setUp", "tearDown", "start_server", "raw", "wait_for_job", "png", "generated"))

    def expect(self, endpoint: str, status: int, body: bytes) -> dict:
        item = ENDPOINTS[endpoint]
        self.assertIn(status, item["status"], endpoint)
        value = json.loads(body) if body[:1] == b"{" else {}
        for field in item.get("response_required", []):
            self.assertIn(field, value, f"{endpoint} lacks {field}")
        return value

    def test_every_endpoint_of_the_contract_answers_as_it_says(self) -> None:
        self.assertEqual("1", self.raw("GET", "/health")[2] and json.loads(self.raw("GET", "/health")[2])["api_version"])
        for name in ("health", "ready", "status", "health-live", "health-ready"):
            status, _, body = self.raw("GET", ENDPOINTS[name]["path"])
            self.expect(name, status, body)
        with patch.object(base.server_api.JobShim, "_generate_image", return_value=self.generated(self.png())):
            status, _, body = self.raw("POST", "/jobs", {"kind": "image", "input": {"prompt": "p"}, "idempotency_key": "contract"})
            job = self.expect("job-submit", status, body)
            self.wait_for_job(job["id"])
        status, _, body = self.raw("GET", f"/jobs/{job['id']}")
        self.expect("job-state", status, body)
        status, response, _ = self.raw("GET", f"/jobs/{job['id']}/result")
        self.assertIn(status, ENDPOINTS["job-result"]["status"])
        for header in ENDPOINTS["job-result"]["response_headers"]:
            self.assertIsNotNone(response.getheader(header), header)
        self.assertEqual(404, self.raw("GET", "/jobs/job-none")[0])
        status, _, _ = self.raw("DELETE", f"/jobs/{job['id']}")
        self.assertIn(status, ENDPOINTS["job-cancel"]["status"])

    def test_the_api_version_is_the_one_of_the_contract(self) -> None:
        self.assertEqual(CONTRACT["api_version"], base.server_config.API_VERSION)

    def test_the_final_states_of_a_job_are_in_the_contract(self) -> None:
        from atom_server.jobs import FINAL_STATES
        self.assertLessEqual(set(FINAL_STATES) | {"queued", "running"}, set(CONTRACT["job_states"]))
        self.assertLessEqual(set(FINAL_STATES), set(CONTRACT["job_states"]))

    def test_without_a_token_the_answer_is_the_one_of_the_contract(self) -> None:
        self.start_server()
        import http.client
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        connection.request("GET", "/status")
        self.assertEqual(CONTRACT["unauthenticated_status"], connection.getresponse().status)

    def test_procedural_music_runs_on_the_server_and_returns_a_checked_artifact(self) -> None:
        from atom_server import music
        self.start_server()
        artifact = b"RIFF" + b"\x00" * 4 + b"WAVE" + b"\x00" * 32
        report = {"seconds": 6, "sample_rate": 48000, "channels": 2, "integrated_lufs": -26, "true_peak_dbtp": -5}
        with patch.object(music, "generate", return_value=(artifact, report)):
            status, _, body = self.raw("POST", "/skills/run", {"skill": "music.generate", "input": {"seconds": 6, "seed": 7}})
        result = self.expect("skill-run", status, body)
        self.assertEqual("windows-cpu", result["execution"]["location"])
        self.assertEqual(report, result["metadata"])
        self.assertEqual(".wav", result["output"]["artifact"]["extension"])
        self.assertEqual(len(artifact), result["output"]["artifact"]["bytes"])


if __name__ == "__main__":
    unittest.main()
