"""examples/copilotkit-agui/scripts/seed.mjs against a stand-in API on loopback: what it writes to .env.local."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SEED = Path(__file__).resolve().parents[2] / "examples" / "copilotkit-agui" / "scripts" / "seed.mjs"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")


def _seed(tmp_path: Path, *, key: str = "pos_0f9e_Ab-c_9", agent_id: str | None = None):
    """Run a copy of the script (it writes next to itself) against an API that answers with `key` and ids."""

    class Api(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path.endswith("/api-keys"):
                body = {"key": key}
            else:
                body = {"id": agent_id if agent_id is not None and self.path.endswith("/agents") else str(uuid.uuid4())}
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    script = tmp_path / "scripts" / "seed.mjs"
    script.parent.mkdir()
    shutil.copy(SEED, script)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Api)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        proc = subprocess.run(
            [NODE, str(script), f"http://127.0.0.1:{server.server_port}", "http://127.0.0.1:1/mcp", "--scripted"],
            capture_output=True, text=True, timeout=60, env={"PATH": "/usr/bin:/bin"},
        )
    finally:
        server.shutdown()
        server.server_close()
    return proc, tmp_path / ".env.local"


def test_the_answers_are_written_to_the_env_file(tmp_path):
    proc, env_file = _seed(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert "PYDANTICOS_API_KEY=pos_0f9e_Ab-c_9\n" in env_file.read_text()
    assert env_file.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("answer", [{"key": "pos_a\nEXTRA=1"}, {"agent_id": "a b"}], ids=["key", "id"])
def test_an_answer_with_other_characters_writes_no_file(tmp_path, answer):
    proc, env_file = _seed(tmp_path, **answer)
    assert proc.returncode != 0
    assert "unexpected" in proc.stderr
    assert "EXTRA" not in proc.stderr
    assert not env_file.exists()
