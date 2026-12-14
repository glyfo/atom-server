"""Jobs of the Atom Server, and the leases of the GPU, without a server."""

from __future__ import annotations

import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest

from tests import _path  # noqa: F401
from atom_server.gpu import GpuAdmissionGate
from atom_server.jobs import Job, JobCancelled, JobError, JobResult, JobTable, parse_range


def writes(data: bytes, media_type: str = "image/png"):  # type: ignore[no-untyped-def]
    def runner(job: Job, workspace: Path) -> JobResult:
        job.running()
        path = workspace / "out.bin"
        path.write_bytes(data)
        return JobResult(path, media_type, {"note": "made"})
    return runner


def wait_for(job: Job, states: tuple[str, ...] = ("succeeded", "failed", "cancelled"), seconds: float = 5.0) -> None:
    end = time.monotonic() + seconds
    while job.state not in states and time.monotonic() < end:
        time.sleep(0.01)
    assert job.state in states, job.state


class JobTableTests(unittest.TestCase):
    def setUp(self) -> None:
        self._directory = TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.table = JobTable(Path(self._directory.name))

    def test_a_job_runs_and_keeps_its_result_with_its_size_and_its_sha256(self) -> None:
        job, created = self.table.submit("image", writes(b"data"), request_id="r1")
        wait_for(job)
        self.assertTrue(created)
        self.assertEqual("succeeded", job.state)
        self.assertEqual((4, hashlib.sha256(b"data").hexdigest(), "image/png", "made"), (job.result["bytes"], job.result["sha256"], job.result["media_type"], job.result["note"]))
        self.assertEqual(b"data", self.table.result_file(job.id)[1].read_bytes())

    def test_the_same_idempotency_key_gives_the_same_job_until_it_fails(self) -> None:
        release = threading.Event()

        def slow(job: Job, workspace: Path) -> JobResult:
            job.running()
            release.wait(5)
            return writes(b"x")(job, workspace)

        first, created_first = self.table.submit("image", slow, request_id="r1", key="k")
        second, created_second = self.table.submit("image", slow, request_id="r2", key="k")
        self.assertEqual((first.id, True, False), (second.id, created_first, created_second))
        release.set()
        wait_for(first)

        def broken(job: Job, workspace: Path) -> JobResult:
            raise RuntimeError("it broke")

        failing, _ = self.table.submit("render", broken, request_id="r3", key="again")
        wait_for(failing)
        self.assertEqual(("failed", "it broke"), (failing.state, failing.error["message"]))
        retry, created = self.table.submit("render", writes(b"y", "video/mp4"), request_id="r4", key="again")
        self.assertTrue(created)
        self.assertNotEqual(failing.id, retry.id)

    def test_a_job_that_is_asked_to_stop_stops(self) -> None:
        started = threading.Event()

        def waits(job: Job, workspace: Path) -> JobResult:
            job.running()
            started.set()
            while True:
                job.check_cancelled()
                time.sleep(0.01)

        job, _ = self.table.submit("image", waits, request_id="r")
        started.wait(2)
        self.table.cancel(job.id)
        wait_for(job)
        self.assertEqual("cancelled", job.state)

    def test_a_job_that_has_not_started_is_cancelled_at_once(self) -> None:
        gate = threading.Event()

        def blocked(job: Job, workspace: Path) -> JobResult:
            gate.wait(5)
            job.check_cancelled()
            return writes(b"z")(job, workspace)

        job, _ = self.table.submit("image", blocked, request_id="r")
        self.assertEqual("queued", job.state)
        self.table.cancel(job.id)
        self.assertEqual("cancelled", job.state)
        gate.set()

    def test_progress_and_the_estimate_are_what_the_runner_reports(self) -> None:
        reported = threading.Event()
        release = threading.Event()

        def steps(job: Job, workspace: Path) -> JobResult:
            job.running()
            job.report(0.5, "sampling", step=6, of=12)
            reported.set()
            release.wait(5)
            return writes(b"p")(job, workspace)

        job, _ = self.table.submit("image", steps, request_id="r")
        reported.wait(2)
        time.sleep(0.05)
        shown = job.to_dict()
        self.assertEqual((0.5, "sampling", 6), (shown["progress"]["completed"], shown["progress"]["detail"], shown["progress"]["step"]))
        self.assertIsNotNone(shown["eta_seconds"])
        release.set()
        wait_for(job)

    def test_the_result_of_a_job_that_is_not_done_is_refused_and_an_unknown_job_is_not_found(self) -> None:
        job, _ = self.table.submit("image", lambda j, w: (_ for _ in ()).throw(RuntimeError("no")), request_id="r")
        wait_for(job)
        with self.assertRaises(JobError) as caught:
            self.table.result_file(job.id)
        self.assertEqual(409, caught.exception.status)
        with self.assertRaises(JobError) as unknown:
            self.table.cancel("job-nope")
        self.assertEqual(404, unknown.exception.status)

    def test_the_sweep_fails_a_job_past_its_deadline_or_silent_and_forgets_the_old_ones(self) -> None:
        stop = threading.Event()

        def hangs(job: Job, workspace: Path) -> JobResult:
            job.running()
            stop.wait(5)
            raise JobCancelled()

        late, _ = self.table.submit("image", hangs, request_id="r", deadline_seconds=10)
        silent, _ = self.table.submit("render", hangs, request_id="r")
        time.sleep(0.05)
        report = self.table.sweep(now=time.time() + 11)
        self.assertEqual([late.id], report["timed_out"])
        self.assertEqual("timeout", late.error["code"])
        table = JobTable(self.table.directory / "other", stall_seconds=0.01)
        quiet, _ = table.submit("render", hangs, request_id="r")
        time.sleep(0.1)
        self.assertEqual([quiet.id], table.sweep()["stalled"])
        stop.set()
        done, _ = self.table.submit("image", writes(b"old"), request_id="r", key="old")
        wait_for(done)
        folder = self.table.directory / done.id
        self.assertTrue(folder.exists())
        self.assertIn(done.id, self.table.sweep(now=time.time() + 3601)["expired"])
        self.assertFalse(folder.exists())
        self.assertIsNone(self.table.get(done.id))
        self.assertTrue(self.table.submit("image", writes(b"new"), request_id="r", key="old")[1])


class RangeTests(unittest.TestCase):
    def test_one_byte_range_is_read_and_what_cannot_be_served_is_refused(self) -> None:
        self.assertIsNone(parse_range(None, 100))
        self.assertEqual((0, 9), parse_range("bytes=0-9", 100))
        self.assertEqual((90, 99), parse_range("bytes=90-", 100))
        self.assertEqual((90, 99), parse_range("bytes=-10", 100))
        self.assertEqual((50, 99), parse_range("bytes=50-5000", 100))
        for bad in ("bytes=100-", "bytes=5-2", "bytes=0-1,5-6", "items=0-1", "bytes=a-b"):
            with self.subTest(bad), self.assertRaises(JobError):
                parse_range(bad, 100)


class LeaseTests(unittest.TestCase):
    def test_a_lease_is_listed_while_it_is_held_and_gone_after(self) -> None:
        gate = GpuAdmissionGate()
        with gate.image(owner="job-1", seconds=60):
            holders = gate.status()["holders"]
            self.assertEqual([("image", "job-1")], [(item["kind"], item["owner"]) for item in holders])
            self.assertEqual(1, gate.status()["active_images"])
        self.assertEqual((0, []), (gate.status()["active_images"], gate.status()["holders"]))

    def test_a_lease_that_is_not_released_in_time_is_released_and_the_next_operation_goes_on(self) -> None:
        gate = GpuAdmissionGate()
        stuck = threading.Event()
        proceeded = threading.Event()

        def holder() -> None:
            with gate.background(owner="job-stuck", seconds=0.2):
                stuck.set()
                proceeded.wait(5)

        threading.Thread(target=holder, daemon=True).start()
        stuck.wait(2)

        def next_image() -> None:
            with gate.image(owner="job-next", seconds=30):
                proceeded.set()

        threading.Thread(target=next_image, daemon=True).start()
        time.sleep(0.3)
        expired = gate.sweep_expired()
        self.assertEqual(["job-stuck"], [lease.owner for lease in expired])
        self.assertTrue(proceeded.wait(3), "the image did not start after the lease of the stuck work expired")
        time.sleep(0.1)
        self.assertEqual(0, gate.status()["active_background_gpu_jobs"])

    def test_releasing_twice_counts_once(self) -> None:
        gate = GpuAdmissionGate()
        with gate.background(owner="a", seconds=60) as lease:
            gate.release(lease)
            gate.release(lease)
        self.assertEqual(0, gate.status()["active_background_gpu_jobs"])


if __name__ == "__main__":
    unittest.main()


class LogPumpTests(unittest.TestCase):
    def test_every_line_of_the_render_service_gets_a_timestamp(self) -> None:
        import io
        import re
        import tempfile
        from pathlib import Path

        from atom_server.hyperframes import pump_log

        path = Path(tempfile.mkdtemp()) / "service.log"
        pump_log(io.BytesIO(b"first\r\nsecond\n"), path)
        lines = path.read_text().splitlines()
        self.assertEqual(2, len(lines))
        self.assertTrue(all(re.match(r"^\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\] ", line) for line in lines))
        self.assertTrue(lines[0].endswith("first") and lines[1].endswith("second"))
