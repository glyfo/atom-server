"""Build contract/openapi.json from contract/atom-server-api.v1.json, so that the contract is also an OpenAPI document.

Run `python scripts/build_openapi.py` after a change of the contract; tests/test_openapi.py fails when the two disagree.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from atom_server import __version__  # noqa: E402

DESCRIPTIONS = {200: "OK", 202: "Accepted: the job was created", 206: "Partial content", 404: "Not found", 416: "Range not satisfiable", 503: "Not ready"}


def build(contract: dict) -> dict:
    paths: dict[str, dict] = {}
    for endpoint in contract["endpoints"]:
        responses: dict[str, dict] = {}
        for code in endpoint["status"]:
            response: dict = {"description": DESCRIPTIONS.get(code, str(code))}
            if code in (200, 202) and endpoint.get("response_required"):
                response["content"] = {"application/json": {"schema": {"type": "object", "required": endpoint["response_required"]}}}
            elif code == 200 and endpoint.get("response_content_type"):
                response["content"] = {endpoint["response_content_type"]: {"schema": {"type": "string", "format": "binary"}}}
            responses[str(code)] = response
        responses["401"] = {"description": "Missing or invalid token"}
        operation: dict = {"operationId": endpoint["id"], "summary": endpoint["id"].replace("-", " "), "responses": responses}
        if endpoint.get("auth"):
            operation["security"] = [{"bearer": []}]
        if endpoint.get("legacy"):
            operation["deprecated"] = True
        if endpoint.get("standard"):
            operation["description"] = f"Follows the {endpoint['standard']}."
        if endpoint.get("request_content_type"):
            operation["requestBody"] = {"content": {endpoint["request_content_type"]: {"schema": {"type": "string", "format": "binary"}}}}
        elif endpoint.get("request"):
            properties = {name: {"description": str(text)} for name, text in endpoint["request"].items()}
            operation["requestBody"] = {"content": {"application/json": {"schema": {"type": "object", "properties": properties}}}}
        paths.setdefault(endpoint["path"], {})[endpoint["method"].lower()] = operation
    return {
        "openapi": "3.1.0",
        "info": {"title": "Atom Server API", "version": __version__, "description": contract["description"], "license": {"name": "Apache-2.0", "identifier": "Apache-2.0"}},
        "servers": [{"url": "http://localhost:9077"}],
        "components": {"securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}},
        "paths": paths,
    }


def main() -> int:
    contract = json.loads((ROOT / "contract" / "atom-server-api.v1.json").read_text(encoding="utf-8"))
    (ROOT / "contract" / "openapi.json").write_text(json.dumps(build(contract), indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
