from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from atom_server.audio import mix_audio


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg and FFprobe are needed")
class RemoteAudioMixTests(unittest.TestCase):
    def test_server_mixer_preserves_video_and_adds_validated_audio(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video, voice, music, output = (root / name for name in ("input.mp4", "voice.wav", "music.wav", "mixed.mp4"))
            commands = (
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=navy:s=320x240:r=24:d=6", "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)],
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=5", "-ac", "1", "-ar", "24000", str(voice)],
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=220:duration=6", "-ac", "2", "-ar", "48000", str(music)],
            )
            for command in commands:
                subprocess.run(command, check=True, capture_output=True, timeout=60)
            report = mix_audio(video, voice, output, music=music, duration_policy="fit")
            self.assertTrue(output.is_file())
            self.assertEqual(".mp4", output.suffix)
            self.assertEqual(320, report["video"]["width"])
            self.assertEqual("aac", report["audio"]["codec"])
            self.assertEqual(output.stat().st_size, report["bytes"])


if __name__ == "__main__":
    unittest.main()
