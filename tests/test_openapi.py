"""contract/openapi.json is generated from the contract: it must be up to date, and describe every route that the contract names."""

from __future__ import annotations

import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("build_openapi", ROOT / "scripts" / "build_openapi.py")
builder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(builder)


class OpenApiTests(unittest.TestCase):
    def test_the_openapi_document_is_up_to_date_with_the_contract(self) -> None:
        contract = json.loads((ROOT / "contract" / "atom-server-api.v1.json").read_text(encoding="utf-8"))
        written = json.loads((ROOT / "contract" / "openapi.json").read_text(encoding="utf-8"))
        self.assertEqual(builder.build(contract), written, "run: python scripts/build_openapi.py")

    def test_every_route_of_the_contract_is_in_the_document_with_a_token(self) -> None:
        written = json.loads((ROOT / "contract" / "openapi.json").read_text(encoding="utf-8"))
        self.assertTrue(written["openapi"].startswith("3.1"))
        for endpoint in json.loads((ROOT / "contract" / "atom-server-api.v1.json").read_text(encoding="utf-8"))["endpoints"]:
            operation = written["paths"][endpoint["path"]][endpoint["method"].lower()]
            self.assertEqual([{"bearer": []}], operation["security"], endpoint["id"])


if __name__ == "__main__":
    unittest.main()
