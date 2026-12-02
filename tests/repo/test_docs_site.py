"""The docs site's generated reference is current, and every command it prints runs.

scripts/gen/docs_reference.py renders the CLI and HTTP reference into
dashboard/lib/generated/reference/*.json from the live code, and resolves every `agentfox ...`
inside a code block under dashboard/app/docs against the click tree. A renamed
command or a removed flag fails here instead of on the website.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def test_the_docs_reference_is_current_and_every_documented_command_exists():
    result = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "gen" / "docs_reference.py"), "--check"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_tool_call_response_contract_is_documented_in_openapi(client):
    spec = client.app.openapi()
    guard = spec["paths"]["/v1/guard/tool_call"]["post"]
    mcp = spec["paths"]["/v1/mcp/call"]["post"]

    assert "Every decision returns HTTP 200" in guard["description"]
    assert "block" in guard["responses"]["200"]["description"]
    assert "approval_id" in guard["responses"]["200"]["description"]

    assert "block returns HTTP 403" in mcp["description"]
    assert "decision API" in mcp["description"]
    assert "approval_id" in mcp["responses"]["403"]["description"]

    reference = json.loads((REPO / "dashboard/lib/generated/reference/api.json").read_text())
    documented = {route["path"]: route for route in reference["routes"]}
    assert documented["/v1/guard/tool_call"]["responses"][0]["status"] == "200"
    assert [r["status"] for r in documented["/v1/mcp/call"]["responses"]] == ["200", "403"]
