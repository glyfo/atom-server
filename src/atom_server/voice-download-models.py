"""Download pinned, public voice model snapshots."""
import json
import sys
from pathlib import Path

from huggingface_hub import snapshot_download

manifest = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
root = Path(sys.argv[2])
for model in manifest["models"].values():
    name = "tts" if model["id"].startswith("hexgrad/") else "transcription"
    snapshot_download(
        repo_id=model["id"], revision=model["revision"],
        allow_patterns=model["files"], local_dir=root / name,
    )
print("Pinned speech models downloaded.")
