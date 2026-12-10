"""Tests for docs/alert-console.sh, run as a subprocess against a stub gateway."""

import base64
import fcntl
import json
import os
import pty
import re
import select
import shutil
import stat
import struct
import subprocess
import termios
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "docs/alert-console.sh"
NOW = 1_796_652_131

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("bash", "curl", "jq", "flock")), reason="needs bash, curl, jq and flock"
)


def alert(id_, **overrides):
    base = {
        "id": id_, "received_at": 1000 + id_, "timestamp": 1000, "level": "warning", "category": "system",
        "title": f"title-{id_}", "message": "msg", "source": "db-01", "client": "acme-co", "metadata": None,
    }
    return {**base, **overrides}


def page(alerts=(), cursor=2000, more=False):
    return 200, {"status": "ok", "timestamp": NOW, "alerts": list(alerts), "next_cursor": cursor, "has_more": more}


def status(scope="all", clients=("acme-co", "beta", "")):
    return 200, {
        "status": "ok", "timestamp": NOW, "version": "3.7.0", "cursor": NOW - 5,
        "account": {"username": "reader", "scope": scope},
        "clients": [
            {"client": name, "last_seen": None, "sources": ["db-01"],
             "counts": {"critical": 1, "warning": 4, "notice": 0, "info": 12, "debug": 0}}
            for name in clients
        ],
        "filters": {
            "levels": ["critical", "warning", "notice", "info", "debug"], "categories": ["security", "system"],
            "limit": {"default": 100, "max": 500},
        },
        "usage": {"docs": "/docs/ALERT_FEED.md", "poll_seconds": 1},
    }


@pytest.fixture
def server():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            srv.requests.append((url.path, query, dict(self.headers)))
            if url.path == "/api/alerts/status":
                code, body = srv.statuses.pop(0) if srv.statuses else srv.status
            elif url.path.startswith("/docs/"):
                code, body = 200, "# Feed docs\n\nbody\x1b[31m\n"
            else:
                code, body = srv.pages.pop(0) if srv.pages else page(cursor=int(query.get("since", 0)))
            self.send_response(code)
            if code == 302:
                self.send_header("Location", "/elsewhere")
            self.end_headers()
            self.wfile.write((body if isinstance(body, str) else json.dumps(body)).encode())

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.requests, srv.pages, srv.statuses, srv.status = [], [], [], status()
    srv.url = f"http://127.0.0.1:{srv.server_port}"
    srv.feed = lambda: [r[1] for r in srv.requests if r[0] == "/api/alerts"]
    threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def configure(directory, server, **settings):
    state = directory / ".alert-console"
    state.mkdir(parents=True, exist_ok=True)
    (state / "config.json").write_text(json.dumps({"url": server.url, "token": "amt_x", **settings}))
    return directory


@pytest.fixture
def view(tmp_path, server):
    return configure(tmp_path, server)


def environment(**extra):
    return {**os.environ, "TZ": "UTC", "LC_ALL": "C.UTF-8", "PAGER": "cat", **extra}


def run(cwd, *args, stdout=subprocess.PIPE, stdin="", **env):
    return subprocess.run(
        ["bash", str(SCRIPT), *args], cwd=cwd, env=environment(**env), input=stdin,
        stdout=stdout, stderr=subprocess.PIPE, text=True, timeout=20,
    )


def cursors(directory):
    return sorted(p.read_text().strip() for p in (directory / ".alert-console").glob("*.cursor"))


def run_tty(cwd, answers, *args, until=None, size=None, stop=b"\x03", **env):
    """Run on a pseudo-terminal, answering each (prompt, reply) in turn. Returns (exit code, screen).

    In the inbox a reply is a keystroke: "" sends Enter. `size` is (rows, columns). Once `until`
    shows, `stop` is typed, or with stop=None the script is sent SIGTERM."""
    pid, fd = pty.fork()
    if pid == 0:
        if size:
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", *size, 0, 0))
        os.chdir(cwd)
        os.execvpe("bash", ["bash", str(SCRIPT), *args], environment(**env))
    screen, seen, answers, deadline = "", 0, list(answers), time.time() + 20
    try:
        while time.time() < deadline:
            if select.select([fd], [], [], 0.1)[0]:
                try:
                    data = os.read(fd, 65536)
                except OSError:
                    break
                if not data:
                    break
                screen += data.decode(errors="replace")
            if answers and answers[0][0] in screen[seen:]:
                time.sleep(0.05)  # let `read -s` turn echo off
                seen = len(screen)
                os.write(fd, (answers.pop(0)[1] + "\n").encode())
            elif until and not answers and until in screen[seen:]:
                os.write(fd, stop) if stop else os.kill(pid, 15)
                until = None
        else:
            os.kill(pid, 9)
            pytest.fail(f"timed out; waiting for {answers[:1]}; screen:\n{screen}")
    finally:
        os.close(fd)
        _, code = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(code), screen


# --- download ---------------------------------------------------------------

def test_script_is_where_the_gateway_can_serve_it():
    # Only docs/ is mounted into the gateway container, so a symlink out of it would 404.
    assert SCRIPT.is_file() and not SCRIPT.is_symlink()
    assert (REPO / "clients/alert-console/alert-console.sh").resolve() == SCRIPT
    assert "/docs/alert-console.sh" in (REPO / "docs/CLIENTNODE.md").read_text()  # what GET /docs returns


# --- requests, status, docs -------------------------------------------------

def test_status_is_readable_and_sends_bearer(server, view):
    result = run(view, "status")
    assert result.returncode == 0, result.stderr
    for text in ("reader", "3.7.0", "acme-co", "(no client)", "critical 1", "db-01"):
        assert text in result.stdout
    assert server.requests[0][2]["Authorization"] == "Bearer amt_x"


def test_status_json(server, view):
    assert json.loads(run(view, "status", "--json").stdout)["cursor"] == NOW - 5


def test_basic_auth(server, tmp_path):
    configure(tmp_path, server, token="", username="u", password='p"\\ é$(x)')
    assert run(tmp_path, "status").returncode == 0
    sent = server.requests[0][2]["Authorization"].removeprefix("Basic ")
    assert base64.b64decode(sent).decode() == 'u:p"\\ é$(x)'


def test_redirects_are_refused(server, view):
    server.status = (302, {})
    assert run(view, "status").returncode == 1
    assert len(server.requests) == 1


def test_curlrc_is_ignored(server, view, tmp_path):
    (tmp_path / ".curlrc").write_text("location\n")
    server.status = (302, {})
    run(view, "status", HOME=str(tmp_path))
    assert len(server.requests) == 1


def test_docs_are_fetched_without_credentials(server, view):
    result = run(view, "docs")
    assert result.returncode == 0, result.stderr
    assert "# Feed docs\n\nbody" in result.stdout and "\x1b" not in result.stdout
    path, _, headers = server.requests[-1]
    assert path == "/docs/ALERT_FEED.md" and "Authorization" not in headers


# --- feed loop --------------------------------------------------------------

def test_first_run_starts_an_hour_back_then_resumes(server, view):
    server.pages = [page([alert(1)], 2000), page([alert(2)], 3000)]
    first = run(view, "--once")
    assert first.returncode == 0, first.stderr
    assert first.stdout == "1970-01-01 00:16:41 WARNING acme-co/db-01: title-1 - msg\n\n"
    assert cursors(view) == ["2000"]
    assert "title-2" in run(view, "--once").stdout
    assert [q["since"] for q in server.feed()] == [str(NOW - 3600), "2000"]
    assert all(q["limit"] == "500" for q in server.feed())
    assert cursors(view) == ["3000"]


def test_follows_has_more_through_an_empty_page(server, view):
    server.pages = [page([alert(1)], 2000, True), page([], 2500, True), page([alert(2)], 3000)]
    assert run(view, "--once").stdout.count("title-") == 2
    assert [q["since"] for q in server.feed()][1:] == ["2000", "2500"]


def test_error_keeps_the_last_good_cursor(server, view):
    server.pages = [page([alert(1)], 2500, True), (503, {"message": "try\x1b later"})]
    result = run(view, "--once")
    assert result.returncode == 1
    assert "503" in result.stderr and "try later" in result.stderr
    assert cursors(view) == ["2500"]


@pytest.mark.parametrize("body", ["<html>login</html>", {"status": "ok"}, ""])
def test_unexpected_200_is_an_error(server, view, body):
    server.pages = [(200, body)]
    assert run(view, "--once").returncode == 1
    assert cursors(view) == []


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="needs /dev/full")
@pytest.mark.parametrize("flags", [(), ("--json",)])
def test_cursor_is_not_saved_when_output_fails(server, view, flags):
    server.pages = [page([alert(1)], 3000)]
    with open("/dev/full", "w") as full:
        assert run(view, "--once", *flags, stdout=full).returncode != 0
    assert cursors(view) == []


def test_corrupt_cursor_is_an_error(server, view):
    run(view, "--once")
    saved = next((view / ".alert-console").glob("*.cursor"))
    saved.write_text("garbage")
    server.requests.clear()
    result = run(view, "--once")
    assert result.returncode == 2 and saved.name in result.stderr
    assert server.feed() == []


@pytest.mark.parametrize("since,expected", [("6h", NOW - 21600), ("30m", NOW - 1800), ("08d", NOW - 691200), ("1234", 1234)])
def test_since_leaves_the_cursor_alone(server, view, since, expected):
    server.pages = [page([], 2000)]
    run(view, "--once")
    assert run(view, "--once", "--since", since).returncode == 0
    assert server.feed()[-1]["since"] == str(expected)
    assert cursors(view) == ["2000"]


def test_json_is_one_object_per_line(server, view):
    nasty = alert(1, title="a\x1b[31m\nb")
    server.pages = [page([nasty, alert(2)])]
    result = run(view, "--once", "--json")
    assert [json.loads(line) for line in result.stdout.splitlines()] == [nasty, alert(2)]
    assert "\x1b" not in result.stdout


def test_text_output_strips_terminal_escapes(server, view):
    server.pages = [page([alert(1, title="a\x1b[31mb\nc", message="x\r\ny\x07\x9b2J‮  é", source="s\x1b")])]
    out = run(view, "--once").stdout
    assert len(out.splitlines()) == 2 and out.endswith("\n\n") and "é" in out  # the alert and its blank line
    assert not any(ch in out for ch in "\x1b\r\x07\x9b‮ ")


def test_long_messages_are_cut_to_100_characters(server, view):
    alerts = [alert(1, message="é" * 100), alert(2, message="é" * 101)]
    server.pages = [page(alerts), page(alerts)]
    first, second = run(view, "--once").stdout.split("\n\n")[:2]
    assert first.endswith(" - " + "é" * 100)
    assert second.endswith(" - " + "é" * 100 + "...")
    result = run(view, "--once", "--json")
    assert [json.loads(line) for line in result.stdout.splitlines()] == alerts


def test_follow_retries_5xx_and_stops_on_403(server, view):
    server.statuses = [(503, {"message": "db"})]
    server.pages = [(503, {"message": "db"}), page([alert(1)], 3000), (403, {"message": "revoked"})]
    result = run(view)
    assert result.returncode == 1
    assert "title-1" in result.stdout and "revoked" in result.stderr
    assert [q["since"] for q in server.feed()][1:] == [str(NOW - 3600), "3000"]


# --- filters ----------------------------------------------------------------

def test_one_client_is_filtered_by_the_server(server, tmp_path):
    configure(tmp_path, server, clients=["acme-co"], levels=["warning", "critical"], source="a&b c")
    run(tmp_path, "--once")
    query = server.feed()[0]
    assert (query["client"], query["levels"], query["source"]) == ("acme-co", "critical,warning", "a&b c")
    assert "categories" not in query


@pytest.mark.parametrize("clients,expected", [("acme-co,beta", [1, 2]), ("-", [3, 4]), ("beta,-", [2, 3, 4])])
def test_several_clients_are_filtered_locally(server, view, clients, expected):
    server.pages = [page([alert(1), alert(2, client="beta"), alert(3, client=None), alert(4, client=""), alert(5, client="x")])]
    result = run(view, "--once", "--json", "--clients", clients)
    assert [json.loads(line)["id"] for line in result.stdout.splitlines()] == expected
    assert "client" not in server.feed()[0]


def test_each_filter_set_has_its_own_cursor(server, view):
    server.pages = [page([], 2000), page([], 3000), page([], 4000)]
    run(view, "--once")
    run(view, "--once", "--levels", "critical,warning")
    run(view, "--once", "--levels", "Warning, critical")
    assert [q["since"] for q in server.feed()] == [str(NOW - 3600), str(NOW - 3600), "3000"]
    assert cursors(view) == ["2000", "4000"]


def test_all_clears_a_saved_filter(server, tmp_path):
    configure(tmp_path, server, clients=["acme-co"], levels=["critical"])
    run(tmp_path, "--once", "--levels", "all", "--clients", "all")
    assert not {"levels", "client"} & set(server.feed()[0])


def test_bad_filters_are_explained(server, view):
    result = run(view, "--once", "--levels", "error")
    assert result.returncode == 2 and "critical" in result.stderr
    assert run(view, "--once", "--clients", "typo").returncode == 0  # may be a disabled client
    assert "typo" in run(view, "--once", "--clients", "typo").stderr
    server.status = status(scope=["acme-co"], clients=["acme-co"])
    server.requests.clear()
    result = run(view, "--once", "--clients", "typo")
    assert result.returncode == 2 and "acme-co" in result.stderr
    assert server.feed() == []


@pytest.mark.parametrize("args", [["--nope"], ["--levels"], ["--levels", ""], ["--since", "soon"], ["bogus"], ["docs", "--once"]])
def test_usage_errors(server, view, args):
    assert run(view, *args).returncode == 2
    assert server.requests == []


# --- directories and locking ------------------------------------------------

def test_two_directories_are_independent_views(server, tmp_path):
    one = configure(tmp_path / "one", server, levels=["critical"])
    two = configure(tmp_path / "two", server, levels=["critical"])
    command = ["bash", str(SCRIPT)]
    quiet = {"env": environment(), "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    live = [subprocess.Popen(command, cwd=d, **quiet) for d in (one, two)]
    try:
        deadline = time.time() + 10
        while not (cursors(one) and cursors(two)) and time.time() < deadline:
            time.sleep(0.05)
        assert cursors(one) and cursors(two)
        assert all(process.poll() is None for process in live)
        blocked = run(one, "--once")
        assert blocked.returncode == 2 and "--since" in blocked.stderr
        assert run(one, "--once", "--since", "1h").returncode == 0
    finally:
        for process in live:
            process.terminate()
            process.wait()
    assert run(one, "--once").returncode == 0  # the lock went with the process


def test_no_config_without_a_terminal(server, tmp_path, view):
    child = tmp_path / "child"
    child.mkdir()
    result = run(child, "--once")
    assert result.returncode == 2 and "config" in result.stderr  # the parent's view is not used
    assert server.requests == [] and list(child.iterdir()) == []


# --- guided setup -----------------------------------------------------------

def test_first_run_sets_up_then_tails_in_colour(server, tmp_path):
    server.pages = [page([alert(1)], 2000)]
    code, screen = run_tty(
        tmp_path,
        [("URL", server.url), ("[1]", ""), ("Token", "amt_secret"), ("Clients [", "9"), ("Clients [", "1,2"),
         ("Levels [", "1 2"), ("Categories [", ""), ("Source", "")],
        until="title-1", TERM="xterm", NO_COLOR="",
    )
    assert code == 0, screen
    assert "amt_secret" not in screen and "\x1b[33mWARNING" in screen
    assert "\x1b[2m[[" in screen and "\x1b[94macme-co/db-01\x1b[0m: title-1" in screen
    state = tmp_path / ".alert-console"
    assert str(state / "config.json") in screen
    config = json.loads((state / "config.json").read_text())
    assert config == {
        "url": server.url, "token": "amt_secret", "username": "", "password": "",
        "clients": ["acme-co", "beta"], "levels": ["critical", "warning"], "categories": [], "source": "",
    }
    assert stat.S_IMODE((state / "config.json").stat().st_mode) == 0o600
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert (state / ".gitignore").read_text() == "*\n"


def test_no_color_is_respected(server, view):
    server.pages = [page([alert(1)], 2000)]
    code, screen = run_tty(view, [], "--once", NO_COLOR="1")
    assert code == 0 and "title-1" in screen and "\x1b[33m" not in screen and "\x1b[94m" not in screen


def test_reconfigure_keeps_values_on_enter(server, tmp_path):
    configure(tmp_path, server, token="", username="u", password="p w\\", clients=["beta"], levels=["critical"], categories=[], source="s")
    path = tmp_path / ".alert-console/config.json"
    before = json.loads(path.read_text())
    code, screen = run_tty(
        tmp_path,
        [("URL", ""), ("[2]", ""), ("Username", ""), ("Password", ""), ("Clients [", ""), ("Levels [", "all"),
         ("Categories [", ""), ("Source", "")],
        "config",
    )
    assert code == 0, screen
    assert json.loads(path.read_text()) == {**before, "levels": []}


def test_saved_credentials_are_not_offered_to_a_new_url(server, tmp_path):
    configure(tmp_path, server, url="http://127.0.0.1:1")
    code, _ = run_tty(tmp_path, [("URL", server.url), ("[1]", ""), ("Token", "")], "config")
    assert code == 2 and server.requests == []


def test_rejected_login_is_tried_once_and_not_saved(server, tmp_path):
    server.status = (401, {"error": "unauthorized"})
    code, screen = run_tty(tmp_path, [("URL", server.url), ("[1]", ""), ("Token", "amt_bad")], "config")
    assert code == 1 and "401" in screen
    assert len(server.requests) == 1
    assert not (tmp_path / ".alert-console").exists()


# --- inbox ------------------------------------------------------------------

def frames(screen):
    """Each inbox frame drawn, as its lines without escape codes."""
    text = screen.replace("\r", "")
    return [re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", frame).split("\n") for frame in text.split("\x1b[H")[1:]]


def test_inbox_tags_each_alert_with_its_age(server, view):
    ages = [2 * 86400, 9000, 600, 30]
    server.pages = [page([alert(i + 1, received_at=NOW - age) for i, age in enumerate(ages)], NOW - 5)]
    code, screen = run_tty(view, [], until="[[just now]]", NO_COLOR="1")
    assert code == 0, screen
    lines = frames(screen)[-1]
    assert "4 unread" in lines[0] and "reader @" in lines[0]
    assert lines[1:9:2] == ["[[2 days ago]]", "[[2.5 hours ago]]", "[[10 minutes ago]]", "[[just now]]"]
    assert [line.split(": ")[-1] for line in lines[2:9:2]] == [f"title-{i} - msg" for i in range(1, 5)]  # no blank lines
    assert lines[9] == "any key: mark read"
    assert screen.startswith("\x1b[?1049h") and screen.rstrip().endswith("\x1b[?1049l")  # the normal screen is back


def test_inbox_key_marks_read(server, view):
    server.pages = [page([alert(1, received_at=NOW - 90)], NOW - 5)]
    code, screen = run_tty(view, [("mark read", "")], until="all caught up", NO_COLOR="1")
    assert code == 0, screen
    assert "0 unread" in frames(screen)[-1][0] and "title-1" not in frames(screen)[-1][-1]
    assert cursors(view) == [str(NOW - 5)]


def test_inbox_pages_through_what_does_not_fit(server, view):
    server.pages = [page([alert(i, received_at=NOW - 600 + i) for i in range(1, 7)], NOW - 5)]
    code, screen = run_tty(view, [("+ 3 more unread", "")], until="any key: mark read", size=(8, 80), NO_COLOR="1")
    assert code == 0, screen
    first = next(f for f in frames(screen) if any("more unread" in line for line in f))
    assert [line for line in first if "title-" in line][-1].endswith("title-3 - msg")
    last = frames(screen)[-1]
    assert "3 unread" in last[0]
    assert [line.split(": ")[-1] for line in last if "title-" in line] == ["title-4 - msg", "title-5 - msg", "title-6 - msg"]
    # Unread alerts are where the next run starts.
    assert cursors(view) == [str(NOW - 596)]
    server.requests.clear()
    run_tty(view, [], until="caught up", NO_COLOR="1")
    assert server.feed()[0]["since"] == str(NOW - 596)


def test_stream_flag_keeps_the_log_on_a_terminal(server, view):
    server.pages = [page([alert(1)], 2000)]
    # SIGTERM, not Ctrl+C: in stream mode a Ctrl+C that lands inside a $(...) can hang bash.
    code, screen = run_tty(view, [], "--stream", until="title-1", stop=None, NO_COLOR="1")
    assert code == -15, screen
    assert "\x1b[?1049h" not in screen and "[[" not in screen
    assert "1970-01-01 00:16:41 WARNING acme-co/db-01: title-1 - msg" in screen
