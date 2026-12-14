"""Put src/ on the path before any test imports the package, so that the tests run from a checkout without installing it."""

import sys
from pathlib import Path

SRC = str(Path(__file__).resolve().parents[1] / "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)
