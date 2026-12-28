from __future__ import annotations

import shutil
import unittest
import wave
from pathlib import Path
from tempfile import TemporaryDirectory

from atom_server.music import MAX_SECONDS, MusicError, generate


@unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is needed")
class RemoteMusicTests(unittest.TestCase):
    def test_generation_returns_a_measured_stereo_wav(self) -> None:
        data, report = generate(6, 17)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "music.wav"
            path.write_bytes(data)
            with wave.open(str(path), "rb") as audio:
                self.assertEqual((2, 48000, 16), (audio.getnchannels(), audio.getframerate(), audio.getsampwidth() * 8))
                self.assertAlmostEqual(6, audio.getnframes() / audio.getframerate(), delta=0.1)
        self.assertEqual(17, report["seed"])
        self.assertIsNotNone(report["integrated_lufs"])
        self.assertLessEqual(float(report["true_peak_dbtp"]), -3)

    def test_invalid_duration_or_seed_is_rejected_before_render(self) -> None:
        for seconds in (4.9, MAX_SECONDS + 0.1, float("nan")):
            with self.subTest(seconds=seconds), self.assertRaises(MusicError):
                generate(seconds)
        with self.assertRaises(MusicError):
            generate(6, True)


if __name__ == "__main__":
    unittest.main()
