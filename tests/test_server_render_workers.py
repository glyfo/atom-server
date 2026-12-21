"""The render of the node: how many browser pages capture at once, and which way they capture."""

from __future__ import annotations

import unittest
from pathlib import Path

from atom_server import hyperframes


class RenderBodyTests(unittest.TestCase):
    def body(self, mode: str = "gpu", **keywords: object) -> dict:
        return hyperframes._producer_render_body(mode, Path("p"), Path("o.mp4"), entry_file="index.html", fps=30, quality="high", render_ms=900000, gpu_encoding=True, **keywords)  # type: ignore[arg-type]

    def test_by_default_one_worker_and_the_screenshot_route_that_works_on_this_node(self) -> None:
        body = self.body()
        self.assertEqual((1, True), (body["workers"], body.get("forceScreenshot")))

    def test_more_workers_are_passed_to_the_producer(self) -> None:
        self.assertEqual(4, self.body(workers=4)["workers"])

    def test_the_fast_route_leaves_the_choice_of_the_capture_to_the_producer(self) -> None:
        self.assertNotIn("forceScreenshot", self.body(capture="fast"))
        self.assertTrue(self.body(capture="screenshot")["forceScreenshot"])

    def test_the_cpu_provider_never_forces_the_screenshot_route(self) -> None:
        self.assertNotIn("forceScreenshot", self.body("cpu"))

    def test_the_limit_of_workers_is_a_number_that_the_node_can_say(self) -> None:
        self.assertGreaterEqual(hyperframes.MAX_RENDER_WORKERS, 1)


if __name__ == "__main__":
    unittest.main()
