"""Tests for skills/alert-manager/scripts/read-alerts.py, run as a subprocess against a stub HTTP server."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "skills/alert-manager/scripts/read-alerts.py"


def alert(id_, **overrides):
    base = {
        "id": id_, "received_at": 1000 + id_, "timestamp": 1000, "level": "warning", "category": "system",
        "title": f"title-{id_}", "message": "msg", "source": "nserver", "client": "home", "metadata": None,
    }
    return {**base, **overrides}


def page(alerts=(), cursor=2000, more=False):
    return 200, {"status": "ok", "timestamp": 5000, "alerts": list(alerts), "next_cursor": cursor, "has_more": more}


@pytest.fixture
def server():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            srv.requests.append((url.path, {k: v[0] for k, v in parse_qs(url.query).items()}, dict(self.headers)))
            status, body = srv.responses.pop(0)
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/elsewhere")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    srv.requests, srv.responses = [], []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def run(server, *args, stdout=subprocess.PIPE, **env):
    environ = {k: v for k, v in os.environ.items() if not k.startswith("ALERT_MANAGER_")}
    environ.update({"ALERT_MANAGER_URL": f"http://127.0.0.1:{server.server_port}", "ALERT_MANAGER_TOKEN": "amt_x"})
    environ.update(env)
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], env=environ, stdout=stdout, stderr=subprocess.PIPE, text=True, timeout=20
    )


def test_status_prints_json_and_sends_bearer(server):
    server.responses = [(200, {"status": "ok", "cursor": 5})]
    result = run(server, "status")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["cursor"] == 5
    assert server.requests[0][0] == "/api/alerts/status"
    assert server.requests[0][2]["Authorization"] == "Bearer amt_x"


def test_basic_auth_is_used_without_a_token(server):
    server.responses = [(200, {})]
    run(server, "status", ALERT_MANAGER_TOKEN="", ALERT_MANAGER_USERNAME="u", ALERT_MANAGER_PASSWORD="p")
    assert server.requests[0][2]["Authorization"] == "Basic dTpw"


def test_missing_credentials_exit_2(server):
    result = run(server, "status", ALERT_MANAGER_TOKEN="")
    assert result.returncode == 2 and server.requests == []


def test_recent_uses_server_time_and_follows_pages(server):
    server.responses = [page(cursor=100_000), page([alert(1)], 90_000, True), page([alert(2)], 100_000)]
    result = run(server, "recent", "--hours", "2", "--levels", "critical,warning")
    assert result.returncode == 0, result.stderr
    assert [line.count("title-") for line in result.stdout.splitlines()] == [1, 1]
    assert [r[1].get("since") for r in server.requests] == [None, str(100_000 - 7200), "90000"]
    assert all(r[1]["levels"] == "critical,warning" for r in server.requests)


def test_poll_first_run_starts_from_now_then_resumes(server, tmp_path):
    state = tmp_path / "cursor"
    server.responses = [page(cursor=2000), page([alert(1)], 3000)]
    assert run(server, "poll", "--state", str(state)).stdout == ""
    assert state.read_text().strip() == "2000"
    result = run(server, "poll", "--state", str(state), "--json")
    assert json.loads(result.stdout)["id"] == 1
    assert server.requests[1][1]["since"] == "2000"
    assert state.read_text().strip() == "3000"


def test_http_error_keeps_the_cursor_and_exits_1(server, tmp_path):
    state = tmp_path / "cursor"
    state.write_text("2000\n")
    server.responses = [page([alert(1)], 2500, True), (503, {"message": "try later"})]
    result = run(server, "poll", "--state", str(state))
    assert result.returncode == 1
    assert "503" in result.stderr and "try later" in result.stderr
    assert state.read_text().strip() == "2500"


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="needs /dev/full")
def test_cursor_is_not_saved_when_output_fails(server, tmp_path):
    state = tmp_path / "cursor"
    state.write_text("2000\n")
    server.responses = [page([alert(1)], 3000)]
    with open("/dev/full", "w") as full:
        assert run(server, "poll", "--state", str(state), stdout=full).returncode != 0
    assert state.read_text().strip() == "2000"


def test_corrupt_state_file_is_an_error_not_a_restart(server, tmp_path):
    state = tmp_path / "cursor"
    state.write_text("garbage")
    assert run(server, "poll", "--state", str(state)).returncode == 2
    assert server.requests == []


def test_text_output_is_one_line_without_control_characters(server):
    nasty = alert(1, title="a\x1b[31mb\nc", message="x\r\ny\x07\x9b2J‮ z")
    server.responses = [page(), page([nasty])]
    out = run(server, "recent", PYTHONIOENCODING="utf-8").stdout
    assert out.count("\n") == 1 and len(out.splitlines()) == 1
    assert not any(ch in out for ch in "\x1b\r\x07\x9b‮ ")


def test_redirects_are_refused_so_credentials_stay_put(server):
    server.responses = [(302, {})]
    assert run(server, "status").returncode == 1
    assert len(server.requests) == 1


def test_follow_retries_transient_errors_but_stops_on_403(server, tmp_path):
    state = tmp_path / "cursor"
    state.write_text("2000")
    server.responses = [(503, {"message": "db"}), page([alert(1)], 3000), (403, {"message": "revoked"})]
    result = run(server, "poll", "--state", str(state), "--follow", "--interval", "1")
    assert result.returncode == 1
    assert "title-1" in result.stdout and "revoked" in result.stderr
    assert [r[1]["since"] for r in server.requests] == ["2000", "2000", "3000"]
