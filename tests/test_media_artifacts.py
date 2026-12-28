from __future__ import annotations

import io
import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from atom_server.media_artifacts import ARTIFACT_TTL_SECONDS, MediaArtifactError, MediaArtifactStore


class MediaArtifactStoreTests(unittest.TestCase):
    def test_upload_is_nonempty_and_bounded(self) -> None:
        with TemporaryDirectory() as directory:
            store = MediaArtifactStore(Path(directory))
            with self.assertRaises(MediaArtifactError):
                store.store(io.BytesIO(b""), 0, None)
            with self.assertRaises(MediaArtifactError):
                store.store(io.BytesIO(b"x"), 1, "bad")

    def test_expired_artifacts_are_removed(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = MediaArtifactStore(root)
            item = store.store(io.BytesIO(b"payload"), 7, None)
            path = store.path(str(item["id"]))
            os.utime(path, (time.time() - ARTIFACT_TTL_SECONDS - 1, time.time() - ARTIFACT_TTL_SECONDS - 1))
            self.assertEqual(1, store.sweep_expired())
            with self.assertRaises(MediaArtifactError):
                store.path(str(item["id"]))


if __name__ == "__main__":
    unittest.main()
