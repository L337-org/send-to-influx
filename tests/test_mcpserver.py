"""Unit tests for johomu.mcpserver (embedded MCP server: OAuth provider,
state persistence, login throttling, and the HTTP surface)."""

import base64
import hashlib
import http.client
import json
import logging
import os
import re
import secrets
import socket
import threading
import time
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urljoin, urlparse

import anyio
from pydantic import AnyHttpUrl, AnyUrl
from starlette.requests import Request
import pytest
from starlette.testclient import TestClient

from johomu.exceptions import ConfigError
from johomu import mcpserver
from johomu.mcpserver import (
    ACCESS_TOKEN_TTL_SECONDS,
    LOGIN_FAILURE_LIMIT,
    LOGIN_TXN_TTL_SECONDS,
    MCP_HTTP_PATH,
    LiveSettings,
    LoginThrottle,
    McpServerRunner,
    OAuthStateStore,
    JohomuOAuthProvider,
    app_options,
    build_mcp_server,
    resolve_state_path,
    run_options,
    start_mcp_server_thread,
)
from johomu.mcp_common import configured_sources

MCP_PUBLIC_URL = "https://mcp.example.org"
# The protected resource these tokens are for. One constant, because a test that spelt it
# differently from the server would be testing a pairing that cannot happen in production.
RESOURCE_SERVER_URL = f"{MCP_PUBLIC_URL}{MCP_HTTP_PATH}"
REDIRECT_URI = "https://claude.ai/api/mcp/auth_callback"
MCP_USER = "gavin"
MCP_PASSWORD = "correct-horse"


@pytest.fixture
def mcp_settings(tmp_path):
    """Settings dict with a fully-enabled mcp block and a temp state file."""
    return {
        "mcp": {
            "bind_address": "127.0.0.1:8420",
            "public_url": MCP_PUBLIC_URL,
            "user": MCP_USER,
            "password": MCP_PASSWORD,
            "state_file": str(tmp_path / "mcp-oauth-state.json"),
        },
    }


@pytest.fixture
def http_client(mcp_settings):
    """TestClient against the built app, with the lifespan running (required by
    the /mcp session manager) and the public hostname as the Host header (so the
    DNS-rebinding allowlist sees what a reverse-proxied request would carry)."""
    server = build_mcp_server(mcp_settings)
    with TestClient(server.streamable_http_app(**app_options(mcp_settings)), base_url=MCP_PUBLIC_URL) as client:
        yield client


def _pkce_pair():
    verifier = secrets.token_urlsafe(43)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    return verifier, challenge


def _make_auth_code(expires_at):
    from mcp.server.auth.provider import AuthorizationCode

    return AuthorizationCode(
        code="c",
        scopes=[],
        expires_at=expires_at,
        client_id="c",
        code_challenge="chal",
        redirect_uri=AnyUrl(REDIRECT_URI),
        redirect_uri_provided_explicitly=True,
    )


def _register_client(client):
    response = client.post(
        "/register",
        json={
            "client_name": "Claude",
            "redirect_uris": [REDIRECT_URI],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["client_id"]


def _authorize_to_login_txn(client, client_id, challenge, state="st4te"):
    response = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
        },
        follow_redirects=False,
    )
    assert response.status_code in (302, 307), response.text
    location = response.headers["location"]
    # The public URL the client was pointed at, which is where the login page must be.
    assert location.startswith(f"{str(client.base_url).rstrip('/')}/login?txn=")
    return parse_qs(urlparse(location).query)["txn"][0]


def _login_for_code(client, txn, state="st4te"):
    response = client.post(
        "/login",
        data={"txn": txn, "username": MCP_USER, "password": MCP_PASSWORD},
        follow_redirects=False,
    )
    assert response.status_code == 302, response.text
    query = parse_qs(urlparse(response.headers["location"]).query)
    assert query["state"] == [state]
    return query["code"][0]


def _full_token_flow(client):
    """Run register -> authorize -> login -> token; returns (client_id, tokens)."""
    client_id = _register_client(client)
    verifier, challenge = _pkce_pair()
    txn = _authorize_to_login_txn(client, client_id, challenge)
    code = _login_for_code(client, txn)
    response = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
        },
    )
    assert response.status_code == 200, response.text
    return client_id, response.json()


def _initialize(client, access_token):
    """Send an MCP initialize with a bearer token and return the response and its message.

    Args:
        client (TestClient): the client to send it through
        access_token (str): the bearer token

    Returns:
        tuple: (the response, the JSON-RPC message, or None when the request was refused)
    """
    response = client.post(
        "/mcp",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        },
    )
    if response.status_code != 200:
        return response, None
    # The reply arrives as JSON or as one server-sent event, depending on what the SDK picks.
    body = response.text
    if body.lstrip().startswith("{"):
        return response, json.loads(body)
    return response, json.loads(next(line[5:] for line in body.splitlines() if line.startswith("data:")))


class TestOAuthStateStore:
    """Tests for the persisted client/refresh-token store."""

    def test_missing_file_starts_empty(self, tmp_path):
        store = OAuthStateStore(str(tmp_path / "absent.json"))
        assert store.clients == {} and store.refresh_tokens == {}

    def test_save_and_reload_round_trip(self, tmp_path):
        path = str(tmp_path / "state.json")
        store = OAuthStateStore(path)
        store.clients["abc"] = {"client_id": "abc"}
        store.refresh_tokens["hash"] = {"client_id": "abc", "expires_at": None}
        store.save()
        reloaded = OAuthStateStore(path)
        assert reloaded.clients == store.clients
        assert reloaded.refresh_tokens == store.refresh_tokens

    def test_state_file_is_owner_only(self, tmp_path):
        path = str(tmp_path / "state.json")
        store = OAuthStateStore(path)
        store.save()
        assert os.stat(path).st_mode & 0o777 == 0o600

    def test_load_tightens_broad_permissions(self, tmp_path):
        """A state file laid down group/other-readable (manual copy/restore) is
        tightened to 0600 on load, not left exposed until the next save()."""
        path = str(tmp_path / "state.json")
        with open(path, "w", encoding="utf8") as f:
            json.dump({"clients": {}, "refresh_tokens": {}}, f)
        os.chmod(path, 0o644)
        OAuthStateStore(path)  # __init__ calls _load()
        assert os.stat(path).st_mode & 0o777 == 0o600

    def test_corrupt_file_warns_and_starts_empty(self, tmp_path, caplog):
        path = str(tmp_path / "state.json")
        with open(path, "w", encoding="utf8") as f:
            f.write("{not json")
        with caplog.at_level(logging.WARNING):
            store = OAuthStateStore(path)
        assert store.clients == {}
        assert any("could not be read" in record.message for record in caplog.records)

    def test_prune_expired_refresh_tokens(self, tmp_path):
        store = OAuthStateStore(str(tmp_path / "state.json"))
        store.refresh_tokens["old"] = {"client_id": "a", "expires_at": time.time() - 1}
        store.refresh_tokens["live"] = {"client_id": "a", "expires_at": time.time() + 1000}
        assert store.prune_expired_refresh_tokens() is True
        assert list(store.refresh_tokens) == ["live"]

    def test_prune_treats_non_numeric_expiry_as_expired(self, tmp_path):
        """A hand-edited/schema-drifted entry with a non-numeric expires_at must
        be dropped, not raise TypeError from comparing str/None to a float."""
        store = OAuthStateStore(str(tmp_path / "state.json"))
        store.refresh_tokens["str_exp"] = {"client_id": "a", "expires_at": "soon"}
        store.refresh_tokens["bool_exp"] = {"client_id": "a", "expires_at": True}
        store.refresh_tokens["not_dict"] = "garbage"
        store.refresh_tokens["never"] = {"client_id": "a"}  # no expires_at = never expires
        store.refresh_tokens["live"] = {"client_id": "a", "expires_at": time.time() + 1000}
        assert store.prune_expired_refresh_tokens() is True
        assert sorted(store.refresh_tokens) == ["live", "never"]

    def test_save_forces_owner_only_over_a_broad_leftover_tmp(self, tmp_path):
        """A leftover .tmp from a previous crash with broad perms must not carry
        those perms onto the state file via os.replace() (os.open only sets mode
        on creation)."""
        path = str(tmp_path / "state.json")
        tmp_leftover = f"{path}.tmp"
        with open(tmp_leftover, "w", encoding="utf8") as f:
            f.write("stale")
        os.chmod(tmp_leftover, 0o666)  # noqa: S103 - the permissive leftover under test
        store = OAuthStateStore(path)
        store.save()
        assert os.stat(path).st_mode & 0o777 == 0o600


class TestLoginThrottle:
    """Tests for the login brute-force lockout."""

    def test_not_locked_below_limit(self):
        throttle = LoginThrottle(limit=3, lockout_seconds=100)
        throttle.record_failure("1.2.3.4")
        throttle.record_failure("1.2.3.4")
        assert throttle.locked_out("1.2.3.4") == 0

    def test_locked_at_limit(self):
        throttle = LoginThrottle(limit=2, lockout_seconds=100)
        throttle.record_failure("1.2.3.4")
        throttle.record_failure("1.2.3.4")
        assert throttle.locked_out("1.2.3.4") > 0
        # A different address is unaffected
        assert throttle.locked_out("5.6.7.8") == 0

    def test_success_resets(self):
        throttle = LoginThrottle(limit=2, lockout_seconds=100)
        throttle.record_failure("1.2.3.4")
        throttle.record_success("1.2.3.4")
        throttle.record_failure("1.2.3.4")
        assert throttle.locked_out("1.2.3.4") == 0

    def test_lockout_expires(self):
        throttle = LoginThrottle(limit=1, lockout_seconds=100)
        throttle.record_failure("1.2.3.4")
        assert throttle.locked_out("1.2.3.4") > 0
        with patch("johomu.mcpserver.time.time", return_value=time.time() + 101):
            assert throttle.locked_out("1.2.3.4") == 0


class TestResolveStatePath:
    """Tests for the state-file path default and override."""

    def test_explicit_setting_wins(self):
        settings = {"mcp": {"state_file": "/var/lib/x/state.json"}}
        assert resolve_state_path(settings) == "/var/lib/x/state.json"

    def test_defaults_next_to_settings_file(self):
        """The non-systemd default, and it must stay that way: a source checkout or a screen
        session is treated as equally first-class here, and there the process is run by
        someone who can write beside their own settings file."""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("STATE_DIRECTORY", None)
            path = resolve_state_path({"mcp": {}}, "/etc/johomu/settings.yaml")
        assert path == "/etc/johomu/mcp-oauth-state.json"

    def test_systemd_state_directory_is_preferred(self):
        """Under the packaged service the file belongs in StateDirectory=, not /etc.

        This is the bug: the service runs as johomu while /etc/johomu is
        root-owned 755, so creating the state file - and the .tmp the atomic write needs
        beside it - failed with PermissionError on every save. Persistence silently degraded
        to nothing and a connected MCP client had to re-authorize after every restart,
        noticed only at upgrades because that is when the service restarts.
        """
        with patch.dict(os.environ, {"STATE_DIRECTORY": "/var/lib/johomu"}):
            path = resolve_state_path({"mcp": {}}, "/etc/johomu/settings.yaml")
        assert path == "/var/lib/johomu/mcp-oauth-state.json"

    def test_only_the_first_state_directory_is_used(self):
        """systemd makes it colon-separated when a unit declares several, so adding a second
        StateDirectory= later must not silently move this file."""
        with patch.dict(os.environ, {"STATE_DIRECTORY": "/var/lib/johomu:/var/lib/other"}):
            path = resolve_state_path({"mcp": {}}, "/etc/johomu/settings.yaml")
        assert path == "/var/lib/johomu/mcp-oauth-state.json"

    def test_a_blank_state_directory_falls_back(self):
        """An empty or whitespace value is not a path. Treating it as one would put the file
        at the filesystem root."""
        for value in ("", "   ", ":"):
            with patch.dict(os.environ, {"STATE_DIRECTORY": value}):
                path = resolve_state_path({"mcp": {}}, "/etc/johomu/settings.yaml")
            assert path == "/etc/johomu/mcp-oauth-state.json", value

    def test_an_explicit_setting_beats_the_state_directory(self):
        """An operator who named a path meant it, systemd or not."""
        with patch.dict(os.environ, {"STATE_DIRECTORY": "/var/lib/johomu"}):
            path = resolve_state_path({"mcp": {"state_file": "/srv/custom/state.json"}})
        assert path == "/srv/custom/state.json"

    def test_the_state_is_actually_writable_where_it_lands(self, tmp_path):
        """The property that was broken, exercised rather than assumed: a save must produce a
        file. Asserting the *path* alone is what let a permanently-failing write go unnoticed -
        save() logs the error and carries on by design, so nothing raises."""
        state_dir = tmp_path / "var-lib"
        state_dir.mkdir()
        with patch.dict(os.environ, {"STATE_DIRECTORY": str(state_dir)}):
            store = OAuthStateStore(resolve_state_path({"mcp": {}}, "/etc/johomu/settings.yaml"))
            store.clients["client-1"] = {"client_id": "client-1"}
            store.save()
        written = state_dir / "mcp-oauth-state.json"
        assert written.is_file(), "save() produced no file"
        assert "client-1" in written.read_text(encoding="utf8")
        assert oct(written.stat().st_mode)[-3:] == "600"

    def test_a_permission_denied_save_is_logged_not_raised(self, tmp_path, caplog):
        """The behaviour that hid the bug, pinned on the failure that actually occurred.

        PermissionError specifically, not "some OSError": that is what a root-owned directory
        gives a service user, and it is the case where the server must keep serving while
        saying clearly that persistence is gone - the log line was the only signal anyone got
        for three releases.

        Raised from a patched os.open rather than by chmod-ing a real directory, so the test
        does not quietly pass when run as root - which it would, since root ignores the mode.
        """
        store = OAuthStateStore(str(tmp_path / "mcp-oauth-state.json"))
        with patch("johomu.mcpserver.os.open", side_effect=PermissionError(13, "Permission denied")):
            with caplog.at_level(logging.ERROR):
                store.save()  # must not raise
        messages = [r.getMessage() for r in caplog.records]
        assert any("Could not persist MCP OAuth state" in m for m in messages), messages
        assert any("Permission denied" in m for m in messages), "the underlying cause must survive"
        assert not (tmp_path / "mcp-oauth-state.json").exists()

    def test_a_missing_directory_is_also_logged_not_raised(self, tmp_path, caplog):
        """The other way a save can fail - a state_file pointing somewhere that does not
        exist. Separate from the permission case rather than standing in for it, because the
        two are different faults and only one of them was the bug."""
        store = OAuthStateStore(str(tmp_path / "nope" / "mcp-oauth-state.json"))
        with caplog.at_level(logging.ERROR):
            store.save()  # must not raise
        assert any("Could not persist MCP OAuth state" in r.getMessage() for r in caplog.records)


class TestBuildServerImport:
    """The SDK-missing failure path of build_mcp_server."""

    def test_missing_mcp_sdk_raises_config_error(self, mcp_settings):
        # A source checkout without the mcp package installed: build_mcp_server's
        # imports fail, and it must surface a clean ConfigError (fatal, not
        # retried) with an actionable message, not a raw ImportError. Simulate the
        # missing module by masking it in sys.modules (import then raises).
        with patch.dict("sys.modules", {"mcp.server.auth.settings": None}):
            with pytest.raises(ConfigError, match="could not be imported"):
                build_mcp_server(mcp_settings)


class TestServerThreadLifecycle:
    """The daemon-thread worker's failure handling in start_mcp_server_thread:
    a ConfigError stops the thread permanently; any other exception is retried."""

    THREAD_SETTINGS = {"mcp": {"bind_address": "127.0.0.1:8420"}}

    def test_config_error_stops_the_thread(self):
        # A ConfigError from build_mcp_server is fatal-not-retryable, so the worker
        # returns and the thread exits rather than looping forever.
        with patch("johomu.mcpserver.build_mcp_server", side_effect=ConfigError("bad")) as build:
            thread = start_mcp_server_thread(self.THREAD_SETTINGS, None)
            thread.join(timeout=5)
        assert not thread.is_alive()
        assert build.call_count == 1  # not retried

    def test_unexpected_error_is_retried_then_a_config_error_stops_it(self):
        # First attempt raises an unexpected error (must be retried, not fatal);
        # the second raises ConfigError to end the loop deterministically. Both
        # being consumed proves the unexpected error was retried, not swallowed
        # into a dead thread. SERVER_RESTART_SECONDS is patched to 0 so there's no
        # real delay (and no flakiness).
        with (
            patch(
                "johomu.mcpserver.build_mcp_server",
                side_effect=[RuntimeError("crash"), ConfigError("give up")],
            ) as build,
            patch("johomu.mcpserver.SERVER_RESTART_SECONDS", 0),
        ):
            thread = start_mcp_server_thread(self.THREAD_SETTINGS, None)
            thread.join(timeout=5)
        assert not thread.is_alive()
        # Two calls: the RuntimeError was retried rather than killing the thread,
        # then the ConfigError on the retry stopped it.
        assert build.call_count == 2


class TestLiveSettings:
    def test_a_read_sees_the_settings_last_put_in_place(self):
        live = LiveSettings({"sources": ["hue"]})
        assert live["sources"] == ["hue"]
        live.replace({"sources": ["speedtest"], "stagger_seconds": 3})
        assert live["sources"] == ["speedtest"]
        assert dict(live) == {"sources": ["speedtest"], "stagger_seconds": 3}
        assert configured_sources(live) == ["speedtest"]


class FakeUvicorn:
    """Stands in for the uvicorn server a runner is serving, to see whether it is told to stop."""

    should_exit = False


class TestTheRunnerFollowsAReload:
    """What McpServerRunner does when the collector settings are reloaded under it."""

    @staticmethod
    def _runner(settings, surface):
        runner = McpServerRunner(settings)
        runner._server = object()
        runner._uvicorn = FakeUvicorn()
        return runner, patch("johomu.mcpserver.advertised_surface", side_effect=surface)

    def test_a_change_that_offers_the_same_keeps_every_session_and_logs_nothing_of_the_candidate(self, caplog):
        caplog.set_level(logging.INFO)
        same = {"tools": ["list_sources"], "resources": [], "templates": [], "prompts": []}
        runner, surface = self._runner({"sources": ["hue"]}, [same, same])

        def build(*_args, **_kwargs):
            logging.info("candidate registration line")

        with surface, patch("johomu.mcpserver.build_mcp_server", side_effect=build):
            note = runner.on_reload({"sources": ["hue"]}, {"sources": ["hue"], "hue": {"interval": 60}})
        assert note is None
        assert runner.settings["hue"] == {"interval": 60}
        assert runner._uvicorn.should_exit is False
        assert not any("candidate registration line" in r.getMessage() for r in caplog.records)

    def test_a_change_outside_sources_that_alters_what_is_offered_replaces_the_server(self, mcp_settings, caplog):
        """A forecast turned on adds its resources with sources: unchanged."""
        caplog.set_level(logging.INFO)
        settings = {
            **mcp_settings,
            "sources": ["openmeteo"],
            "openmeteo": {"db": "w", "interval": 900, "latitude": 51.5, "longitude": -0.1},
        }
        runner = McpServerRunner(settings)
        runner._server = runner._build()
        runner._uvicorn = FakeUvicorn()
        changed = {**settings, "openmeteo": {**settings["openmeteo"], "forecast_hours": [1, 24]}}
        with patch("johomu.mcpserver.threading.Timer"):
            note = runner.on_reload(settings, changed)
        assert note is not None and "schema://openmeteo_forecast" in note
        assert runner._next is not None
        # The candidate is used, so what building it logged is logged.
        assert any("MCP server rebuilding" in r.getMessage() for r in caplog.records)

    def test_a_sources_change_that_offers_the_same_keeps_every_session(self):
        same = {"tools": ["list_sources"], "resources": [], "templates": [], "prompts": []}
        runner, surface = self._runner({"sources": ["hue"]}, [same, same])
        with surface, patch("johomu.mcpserver.build_mcp_server") as build:
            note = runner.on_reload({"sources": ["hue"]}, {"sources": ["hue", "openmeteo"]})
        assert note is None
        assert build.call_count == 1
        assert runner._next is None
        assert runner._uvicorn.should_exit is False

    def test_a_sources_change_that_alters_what_is_offered_replaces_the_server(self, caplog):
        caplog.set_level(logging.INFO)
        before = {"tools": ["list_sources"], "resources": [], "templates": [], "prompts": []}
        after = {"tools": ["list_sources", "speedtest_run"], "resources": [], "templates": [], "prompts": []}
        runner, surface = self._runner({"sources": ["hue"]}, [before, after])
        with (
            surface,
            patch("johomu.mcpserver.build_mcp_server") as build,
            patch("johomu.mcpserver.REBUILD_DELAY_SECONDS", 0.01),
        ):
            note = runner.on_reload({"sources": ["hue"]}, {"sources": ["hue", "speedtest"]})
            deadline = time.monotonic() + 5
            while not runner._uvicorn.should_exit and time.monotonic() < deadline:
                time.sleep(0.01)
        assert runner._next is build.return_value
        assert runner._uvicorn.should_exit is True
        assert note is not None and "'speedtest_run'" in note and "reconnect" in note
        assert any("MCP server rebuilding" in r.getMessage() for r in caplog.records)

    def test_a_second_change_before_the_first_is_served_stops_the_server_only_once(self):
        before = {"tools": ["list_sources"], "resources": [], "templates": [], "prompts": []}
        middle = {"tools": ["list_sources", "speedtest_run"], "resources": [], "templates": [], "prompts": []}
        after = {
            "tools": ["hue_set_light", "list_sources", "speedtest_run"],
            "resources": [],
            "templates": [],
            "prompts": [],
        }
        runner, surface = self._runner({"sources": ["hue"]}, [before, middle, middle, after])
        with surface, patch("johomu.mcpserver.build_mcp_server", side_effect=["first", "second"]):
            with patch("johomu.mcpserver.threading.Timer"):
                first = runner.on_reload({"sources": ["hue"]}, {"sources": ["hue", "speedtest"]})
                second = runner.on_reload({"sources": ["hue", "speedtest"]}, {"sources": ["hue", "speedtest", "x"]})
        # The second is compared with the replacement already waiting, not the server serving.
        assert first is not None and "'speedtest_run'" in first
        assert second is not None and "'hue_set_light'" in second and "speedtest_run" not in second
        assert runner._next == "second"
        runner._stop_current()
        assert runner._uvicorn.should_exit is True
        # The replacement is now being served: a stop left over from the first change does nothing.
        runner._next, runner._uvicorn = None, FakeUvicorn()
        runner._stop_current()
        assert runner._uvicorn.should_exit is False

    def test_what_a_failing_candidate_logged_is_not_lost(self, caplog):
        caplog.set_level(logging.INFO)
        runner = McpServerRunner({"sources": ["hue"]})
        runner._server = object()

        def build(*_args, **_kwargs):
            logging.warning("the reason the build is about to fail")
            raise RuntimeError("build failed")

        with patch("johomu.mcpserver.build_mcp_server", side_effect=build), pytest.raises(RuntimeError):
            runner.on_reload({"sources": ["hue"]}, {"sources": ["hue", "x"]})
        assert "the reason the build is about to fail" in caplog.text

    def test_the_replacement_keeps_the_oauth_provider(self):
        runner = McpServerRunner({"sources": []})
        provider = object()
        runner._server = type("Built", (), {"johomu_provider": provider})()
        with patch("johomu.mcpserver.build_mcp_server") as build:
            runner._build()
        assert build.call_args.kwargs["provider"] is provider

    def test_the_runner_listens_to_the_pool(self):
        pool = MagicMock()
        runner = McpServerRunner({"sources": []}, pool=pool)
        pool.subscribe.assert_called_once_with(runner.on_reload)


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _request(port, method, path, body=None, headers=None):
    """Send one request to a local port as the reverse proxy would, with the public Host header.

    Returns:
        tuple: (status, body text), or (None, the error) where nothing is listening yet
    """
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(
            method, path, body=body, headers={"Host": urlparse(MCP_PUBLIC_URL).hostname or "", **(headers or {})}
        )
        response = connection.getresponse()
        return response.status, response.read().decode("utf-8", "replace")
    except OSError as exc:
        return None, str(exc)
    finally:
        connection.close()


def _wait_until_serving(port):
    deadline = time.monotonic() + 10
    while _request(port, "GET", "/.well-known/oauth-authorization-server")[0] != 200:
        assert time.monotonic() < deadline, "the server did not start listening"
        time.sleep(0.05)


class TestARealServerIsReplaced:
    """A real server on a real port, replaced by a reload that adds a tool."""

    def test_a_client_s_token_still_works_after_the_server_is_replaced(self, mcp_settings):
        port = _free_port()
        settings = {
            **mcp_settings,
            "mcp": {**mcp_settings["mcp"], "bind_address": f"127.0.0.1:{port}"},
            "sources": [],
            "speedtest": {"db": "speedtest_db", "interval": 3600, "mcp_read_write": True},
        }
        runner = McpServerRunner(settings)
        served = []

        def serve():
            while True:
                replaced = runner.serve_once()
                served.append(replaced)
                if not replaced:
                    return

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        _wait_until_serving(port)
        first = runner._server
        assert first is not None
        # The token is issued by the first server's provider, through an app of its own.
        with TestClient(first.streamable_http_app(**app_options(settings)), base_url=MCP_PUBLIC_URL) as client:
            _client_id, tokens = _full_token_flow(client)
        with patch("johomu.mcpserver.REBUILD_DELAY_SECONDS", 0.01):
            note = runner.on_reload(settings, {**settings, "sources": ["speedtest"]})
        assert note is not None and "state://speedtest" in note
        deadline = time.monotonic() + 15
        while (runner._server is first or not served) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert served == [True]
        _wait_until_serving(port)
        assert "state://speedtest" in mcpserver.advertised_surface(runner._server)["resources"]
        status, body = _request(
            port,
            "POST",
            "/mcp",
            body=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "0"},
                    },
                }
            ),
            headers={
                "Authorization": f"Bearer {tokens['access_token']}",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
        )
        assert status == 200, body
        assert '"result"' in body
        runner._uvicorn.should_exit = True
        thread.join(15)
        assert not thread.is_alive()


class TestHttpSurface:
    """Tests against the real Starlette app the SDK builds."""

    def test_mcp_endpoint_requires_auth(self, http_client):
        response = http_client.post("/mcp", json={})
        assert response.status_code == 401
        assert "Bearer" in response.headers.get("WWW-Authenticate", "")

    def test_metadata_advertises_public_url(self, http_client):
        response = http_client.get("/.well-known/oauth-authorization-server")
        assert response.status_code == 200
        metadata = response.json()
        assert metadata["issuer"].rstrip("/") == MCP_PUBLIC_URL
        for endpoint in ("authorization_endpoint", "token_endpoint", "registration_endpoint"):
            assert metadata[endpoint].startswith(MCP_PUBLIC_URL)

    def test_full_flow_reaches_authenticated_endpoint(self, http_client):
        _client_id, tokens = _full_token_flow(http_client)
        response = http_client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {tokens['access_token']}",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "0"},
                },
            },
        )
        assert response.status_code == 200, response.text

    def test_it_gives_its_name_as_johomu(self, http_client):
        """The name a client is told at initialize, which a client shows its user."""
        _client_id, tokens = _full_token_flow(http_client)
        response, message = _initialize(http_client, tokens["access_token"])
        assert response.status_code == 200, response.text
        assert message is not None
        assert message["result"]["serverInfo"]["name"] == "johomu"

    def test_login_with_unknown_txn_rejected(self, http_client):
        assert http_client.get("/login", params={"txn": "nope"}).status_code == 400
        response = http_client.post("/login", data={"txn": "nope", "username": MCP_USER, "password": MCP_PASSWORD})
        assert response.status_code == 400

    def test_wrong_password_rejected_and_logged(self, http_client, caplog):
        client_id = _register_client(http_client)
        _verifier, challenge = _pkce_pair()
        txn = _authorize_to_login_txn(http_client, client_id, challenge)
        with caplog.at_level(logging.WARNING):
            response = http_client.post(
                "/login", data={"txn": txn, "username": "attacker-supplied", "password": "wrong"}
            )
        assert response.status_code == 401
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("Failed MCP login attempt" in record.message for record in warnings)
        # The attacker-controlled username must not appear in the WARNING line.
        assert all("attacker-supplied" not in record.getMessage() for record in warnings)

    def test_login_form_action_is_root_absolute(self, http_client):
        """The form action must be the root-absolute /login, not a relative
        "login". Both happen to resolve to /login when the page is served at
        /login (no trailing slash), but the relative form resolves to
        /login/login the moment a trailing slash appears (a proxy rewrite, a
        route change) - the absolute form is robust against that. The
        direct-POST tests never render the form, so this is the only guard on
        the action attribute."""
        client_id = _register_client(http_client)
        _verifier, challenge = _pkce_pair()
        txn = _authorize_to_login_txn(http_client, client_id, challenge)
        page = http_client.get("/login", params={"txn": txn})
        form = re.search(r'<form[^>]*action="([^"]*)"', page.text)
        assert form is not None, page.text
        action = form.group(1)
        assert action == "/login"
        # Robust even under a trailing-slash base a relative action would break on.
        assert urlparse(urljoin(f"{MCP_PUBLIC_URL}/login/?txn={txn}", action)).path == "/login"
        # And a POST to that action actually completes the login.
        response = http_client.post(
            action, data={"txn": txn, "username": MCP_USER, "password": MCP_PASSWORD}, follow_redirects=False
        )
        assert response.status_code == 302

    def test_lockout_after_repeated_failures(self, http_client):
        client_id = _register_client(http_client)
        _verifier, challenge = _pkce_pair()
        txn = _authorize_to_login_txn(http_client, client_id, challenge)
        for _ in range(LOGIN_FAILURE_LIMIT):
            response = http_client.post("/login", data={"txn": txn, "username": MCP_USER, "password": "wrong"})
            assert response.status_code == 401
        response = http_client.post("/login", data={"txn": txn, "username": MCP_USER, "password": MCP_PASSWORD})
        assert response.status_code == 429
        assert "Retry-After" in response.headers

    def test_refresh_token_rotation(self, http_client):
        client_id, tokens = _full_token_flow(http_client)
        response = http_client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": client_id,
            },
        )
        assert response.status_code == 200, response.text
        rotated = response.json()
        assert rotated["refresh_token"] != tokens["refresh_token"]
        # The consumed refresh token is dead
        response = http_client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": client_id,
            },
        )
        assert response.status_code == 400

    def test_auth_code_is_single_use(self, http_client):
        client_id = _register_client(http_client)
        verifier, challenge = _pkce_pair()
        txn = _authorize_to_login_txn(http_client, client_id, challenge)
        code = _login_for_code(http_client, txn)
        token_request = {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
        }
        assert http_client.post("/token", data=token_request).status_code == 200
        assert http_client.post("/token", data=token_request).status_code == 400

    def test_state_file_never_contains_raw_refresh_token(self, http_client, mcp_settings):
        client_id, tokens = _full_token_flow(http_client)
        with open(mcp_settings["mcp"]["state_file"], encoding="utf8") as f:
            raw = f.read()
        assert tokens["refresh_token"] not in raw
        assert hashlib.sha256(tokens["refresh_token"].encode()).hexdigest() in raw
        assert client_id in raw

    def test_state_survives_server_restart(self, http_client, mcp_settings):
        """The core persistence AC: a refresh token issued by one server instance
        is honoured by a fresh instance built over the same state file - i.e. the
        Claude connector survives a service restart without re-authenticating."""
        client_id, tokens = _full_token_flow(http_client)
        restarted = build_mcp_server(mcp_settings)
        with TestClient(restarted.streamable_http_app(**app_options(mcp_settings)), base_url=MCP_PUBLIC_URL) as second:
            response = second.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": tokens["refresh_token"],
                    "client_id": client_id,
                },
            )
            assert response.status_code == 200, response.text


class TestProviderInternals:
    """Direct provider tests for behaviour the HTTP layer can't easily reach."""

    @pytest.fixture
    def provider(self, tmp_path):
        return JohomuOAuthProvider(
            public_url=MCP_PUBLIC_URL,
            expected_user=MCP_USER,
            expected_password=MCP_PASSWORD,
            state_store=OAuthStateStore(str(tmp_path / "state.json")),
            resource_server_url=RESOURCE_SERVER_URL,
        )

    def test_expired_access_token_rejected(self, provider):
        from mcp.server.auth.provider import AccessToken

        provider._access_tokens["tok"] = AccessToken(
            token="tok", client_id="c", scopes=[], expires_at=int(time.time() - 1)
        )
        assert anyio.run(provider.load_access_token, "tok") is None
        assert "tok" not in provider._access_tokens

    def test_live_access_token_expiry_is_bounded(self, provider):
        from mcp.shared.auth import OAuthClientInformationFull

        client = OAuthClientInformationFull(client_id="c", redirect_uris=[AnyUrl(REDIRECT_URI)])
        tokens = provider._issue_tokens(client, [], subject=MCP_USER)
        access = anyio.run(provider.load_access_token, tokens.access_token)
        assert access is not None
        assert access.expires_at <= time.time() + ACCESS_TOKEN_TTL_SECONDS + 1

    def test_login_transaction_expires(self, provider):
        provider._transactions["txn"] = {
            "client_id": "c",
            "params": None,
            "created_at": time.time() - LOGIN_TXN_TTL_SECONDS - 1,
        }
        assert provider.transaction_valid("txn") is False
        assert "txn" not in provider._transactions

    def test_revoke_refresh_token_persists_removal(self, provider, tmp_path):
        from mcp.shared.auth import OAuthClientInformationFull

        client = OAuthClientInformationFull(client_id="c", redirect_uris=[AnyUrl(REDIRECT_URI)])
        tokens = provider._issue_tokens(client, [], subject=MCP_USER)
        refresh = anyio.run(provider.load_refresh_token, client, tokens.refresh_token)
        assert refresh is not None
        anyio.run(provider.revoke_token, refresh)
        assert anyio.run(provider.load_refresh_token, client, tokens.refresh_token) is None
        with open(str(tmp_path / "state.json"), encoding="utf8") as f:
            assert json.load(f)["refresh_tokens"] == {}

    def test_check_credentials_requires_both_halves(self, provider):
        assert provider.check_credentials(MCP_USER, MCP_PASSWORD) is True
        assert provider.check_credentials(MCP_USER, "wrong") is False
        assert provider.check_credentials("wrong", MCP_PASSWORD) is False

    def test_revoke_access_token_object(self, provider):
        from mcp.server.auth.provider import AccessToken

        provider._access_tokens["tok"] = AccessToken(token="tok", client_id="c", scopes=[])
        anyio.run(provider.revoke_token, AccessToken(token="tok", client_id="c", scopes=[]))
        assert "tok" not in provider._access_tokens

    def test_revoke_tolerates_raw_string_token(self, provider):
        """revoke_token must not raise AttributeError if handed a token value
        without a .token attribute (a raw string / future representation)."""
        provider._access_tokens["raw"] = object()
        anyio.run(provider.revoke_token, "raw")  # must not raise
        assert "raw" not in provider._access_tokens
        # An unknown token stays a silent no-op.
        anyio.run(provider.revoke_token, "never-seen")

    def test_malformed_client_entry_is_dropped_not_raised(self, provider, caplog):
        provider.state.clients["bad"] = {"redirect_uris": "not-a-list"}
        with caplog.at_level(logging.WARNING):
            assert anyio.run(provider.get_client, "bad") is None
        assert "bad" not in provider.state.clients
        assert any("malformed MCP OAuth client entry" in record.message for record in caplog.records)

    def test_malformed_refresh_entry_is_dropped_not_raised(self, provider, caplog):
        from johomu.mcpserver import _hash_token

        provider.state.refresh_tokens[_hash_token("tok1")] = {"scopes": []}  # no client_id
        provider.state.refresh_tokens[_hash_token("tok2")] = "not-a-dict"
        with caplog.at_level(logging.WARNING):
            assert anyio.run(provider.load_refresh_token, None, "tok1") is None
            assert anyio.run(provider.load_refresh_token, None, "tok2") is None
        assert provider.state.refresh_tokens == {}

    def test_minting_a_code_prunes_expired_ones(self, provider):
        """A client that completes /login but never calls /token must not grow
        _auth_codes without bound: minting a new code drops expired ones."""
        from mcp.server.auth.provider import AuthorizationParams

        provider._auth_codes["stale"] = _make_auth_code(expires_at=time.time() - 1)
        provider._auth_codes["fresh"] = _make_auth_code(expires_at=time.time() + 1000)
        params = AuthorizationParams(
            state="s",
            scopes=[],
            code_challenge="chal",
            redirect_uri=AnyUrl(REDIRECT_URI),
            redirect_uri_provided_explicitly=True,
        )
        provider._transactions["txn"] = {"client_id": "c", "params": params, "created_at": time.time()}
        provider.complete_authorization("txn", subject=MCP_USER)
        assert "stale" not in provider._auth_codes
        assert "fresh" in provider._auth_codes


class TestPublicUrlWithPort:
    """A non-443 public_url must produce well-formed Host/Origin allowlist
    entries (netloc for the exact match, port-less hostname for the wildcard -
    never a malformed \"host:port:*\")."""

    def test_allowlists_are_well_formed(self, tmp_path):
        settings = {
            "mcp": {
                "bind_address": "127.0.0.1:8420",
                "public_url": "https://mcp.example.org:8443",
                "user": MCP_USER,
                "password": MCP_PASSWORD,
                "state_file": str(tmp_path / "state.json"),
            },
        }
        build_mcp_server(settings)
        security = app_options(settings)["transport_security"]
        # Exact-membership checks (these are lists of allowlist entries, not URLs to
        # match a substring against); expressed as set subsets so a static analyser
        # doesn't misread them as incomplete URL-substring sanitisation.
        assert {"mcp.example.org:8443", "mcp.example.org:*"} <= set(security.allowed_hosts)
        assert not any(entry.count(":") > 1 for entry in security.allowed_hosts if "[" not in entry)
        assert {"https://mcp.example.org:8443"} <= set(security.allowed_origins)

    def test_ipv6_public_url_entries_keep_their_brackets(self, tmp_path):
        settings = {
            "mcp": {
                "bind_address": "127.0.0.1:8420",
                "public_url": "https://[2001:db8::5]:8443",
                "user": MCP_USER,
                "password": MCP_PASSWORD,
                "state_file": str(tmp_path / "state.json"),
            },
        }
        build_mcp_server(settings)
        security = app_options(settings)["transport_security"]
        # Exact-membership checks (see test_allowlists_are_well_formed), as set subsets.
        assert {"[2001:db8::5]:8443", "[2001:db8::5]:*"} <= set(security.allowed_hosts)
        assert not any(entry.startswith("2001") for entry in security.allowed_hosts)
        assert {"https://[2001:db8::5]:8443", "https://[2001:db8::5]"} <= set(security.allowed_origins)

    def test_proxied_request_with_ported_host_header_is_served(self, tmp_path):
        settings = {
            "mcp": {
                "bind_address": "127.0.0.1:8420",
                "public_url": "https://mcp.example.org:8443",
                "user": MCP_USER,
                "password": MCP_PASSWORD,
                "state_file": str(tmp_path / "state.json"),
            },
        }
        server = build_mcp_server(settings)
        with TestClient(
            server.streamable_http_app(**app_options(settings)), base_url="https://mcp.example.org:8443"
        ) as client:
            response = client.get("/.well-known/oauth-authorization-server")
            assert response.status_code == 200
            assert response.json()["issuer"].rstrip("/") == "https://mcp.example.org:8443"


class TestTransportOptions:
    """mcp 2.x takes the transport options per-app/per-run instead of on the
    server constructor as 1.x did, so nothing about a built server proves the
    DNS-rebinding allowlist is in effect. These assert the two builders stay in
    step and keep carrying the security-relevant option."""

    SETTINGS = {
        "mcp": {
            "bind_address": "192.168.1.5:9001",
            "public_url": "https://mcp.example.org",
            "user": MCP_USER,
            "password": MCP_PASSWORD,
        },
    }

    def test_app_options_carry_transport_security_and_path(self):
        options = app_options(self.SETTINGS)
        assert options["transport_security"].enable_dns_rebinding_protection is True
        assert options["streamable_http_path"] == MCP_HTTP_PATH
        assert options["host"] == "192.168.1.5"

    def test_run_options_are_app_options_plus_the_port(self):
        # A new app-level option must reach run() too - run_options() derives from
        # app_options() precisely so this can't drift, and this fails if it stops.
        run = run_options(self.SETTINGS)
        app = app_options(self.SETTINGS)
        assert set(run) - set(app) == {"port"}
        assert run["port"] == 9001
        assert run["streamable_http_path"] == app["streamable_http_path"]

    def test_every_streamable_app_option_is_accepted_by_the_sdk(self):
        # Guards against a future SDK renaming one of these: a wrong keyword would
        # otherwise only surface as a TypeError at service start, not in CI.
        import inspect

        from mcp.server.mcpserver import MCPServer

        accepted = set(inspect.signature(MCPServer.streamable_http_app).parameters)
        assert set(app_options(self.SETTINGS)) <= accepted
        run_accepted = set(inspect.signature(MCPServer.run_streamable_http_async).parameters)
        assert set(run_options(self.SETTINGS)) <= run_accepted

    def test_bad_bind_address_is_a_config_error(self):
        with pytest.raises(ConfigError):
            app_options({"mcp": {"bind_address": "no-port", "public_url": "https://mcp.example.org"}})


class TestPreviousReleaseStateFile:
    """Upgrade compatibility for the persisted OAuth state.

    The whole point of mcp.state_file is that a service restart - which every
    packaged upgrade performs - does not force the Claude connector to
    re-authenticate. A client record is stored as the SDK's own
    OAuthClientInformationFull.model_dump(), so an SDK model change can silently
    invalidate every stored registration: get_client() returns None, and the user
    discovers it as a broken connector rather than as a failed upgrade.

    CLIENT_RECORD_1_28_1 was captured verbatim from mcp 1.28.1 - the release this
    project shipped before the 2.x port - rather than written to match what the
    current SDK happens to emit, which would assert nothing about upgrades.
    """

    CLIENT_RECORD_1_28_1 = {
        "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
        "token_endpoint_auth_method": "client_secret_post",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "scope": None,
        "client_name": "Claude",
        "client_uri": None,
        "logo_uri": None,
        "contacts": None,
        "tos_uri": None,
        "policy_uri": None,
        "jwks_uri": None,
        "jwks": None,
        "software_id": None,
        "software_version": None,
        "client_id": "abc-123",
        "client_secret": "s3cret",
        "client_id_issued_at": None,
        "client_secret_expires_at": None,
    }

    def test_client_registered_by_the_previous_release_still_resolves(self, tmp_path):
        state_file = tmp_path / "state.json"
        state_file.write_text(
            json.dumps({"clients": {"abc-123": self.CLIENT_RECORD_1_28_1}, "refresh_tokens": {}}),
            encoding="utf8",
        )
        provider = JohomuOAuthProvider(
            public_url=MCP_PUBLIC_URL,
            expected_user=MCP_USER,
            expected_password=MCP_PASSWORD,
            state_store=OAuthStateStore(str(state_file)),
            resource_server_url=RESOURCE_SERVER_URL,
        )
        client = anyio.run(provider.get_client, "abc-123")
        assert client is not None, "a client registered under mcp 1.28.1 no longer loads"
        assert client.client_id == "abc-123"
        assert client.token_endpoint_auth_method == "client_secret_post"
        assert client.redirect_uris is not None
        assert [str(u) for u in client.redirect_uris] == ["https://claude.ai/api/mcp/auth_callback"]


class TestTokensAreBoundToThisResource:
    """RFC 8707 resource indicators. A token minted for one protected resource must not work
    against another, which is what stops a token obtained from this server being replayed
    somewhere else - and stops one obtained elsewhere being presented here.

    The check was off by omission until the mcp 2.2.0 bump warned about it, and 2.2.0 also
    says 3.0 turns it on by default wherever `resource_server_url` is set. Turning it on
    without stamping the resource on issued tokens would have refused every token this
    server had minted, so the pair is one change and these tests cover both halves.
    """

    @staticmethod
    def _backend(provider):
        """Return the SDK's bearer backend wired the way the server wires it.

        Args:
            provider (JohomuOAuthProvider): the provider under test

        Returns:
            BearerAuthBackend: the backend, validating against this server's resource
        """
        from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend
        from mcp.server.auth.provider import ProviderTokenVerifier

        # The same wrapper the SDK puts round an auth_server_provider, so this drives the
        # real path rather than a convenient one.
        return BearerAuthBackend(
            token_verifier=ProviderTokenVerifier(provider), resource_server_url=AnyHttpUrl(RESOURCE_SERVER_URL)
        )

    @staticmethod
    def _issue(provider):
        """Mint a token pair the way the token endpoint does.

        Args:
            provider (JohomuOAuthProvider): the provider under test

        Returns:
            OAuthToken: the issued pair
        """
        from mcp.shared.auth import OAuthClientInformationFull

        client = OAuthClientInformationFull(
            client_id="c", client_secret="s", redirect_uris=[AnyUrl("https://example.org/cb")]
        )
        return provider._issue_tokens(client, ["read"], subject="gavin")

    @pytest.fixture
    def provider(self, tmp_path):
        """Yield a provider bound to this server's own resource.

        Yields:
            JohomuOAuthProvider: the provider
        """
        yield JohomuOAuthProvider(
            public_url=MCP_PUBLIC_URL,
            expected_user=MCP_USER,
            expected_password=MCP_PASSWORD,
            state_store=OAuthStateStore(str(tmp_path / "state.json")),
            resource_server_url=RESOURCE_SERVER_URL,
        )

    def test_an_issued_token_carries_this_server_s_resource(self, provider):
        issued = self._issue(provider)
        record = anyio.run(provider.load_access_token, issued.access_token)
        assert record.resource == RESOURCE_SERVER_URL

    def test_a_token_this_server_issued_is_accepted(self, provider):
        """The half that would break everything if the resource were not stamped: with the
        check on and no resource on the token, the server refuses its own tokens."""
        issued = self._issue(provider)
        request = Request({"type": "http", "headers": [(b"authorization", f"Bearer {issued.access_token}".encode())]})
        assert anyio.run(self._backend(provider).authenticate, request) is not None

    def test_a_token_carrying_no_resource_is_refused(self, provider):
        """The shape every token had before this change."""
        from mcp.server.auth.provider import AccessToken

        provider._access_tokens["bare"] = AccessToken(
            token="bare", client_id="c", scopes=["read"], expires_at=int(time.time() + 300), subject="gavin"
        )
        request = Request({"type": "http", "headers": [(b"authorization", b"Bearer bare")]})
        assert anyio.run(self._backend(provider).authenticate, request) is None

    def test_a_token_issued_for_another_resource_is_refused(self, provider):
        """The attack the indicator exists for: a token minted for somebody else's resource,
        presented here."""
        from mcp.server.auth.provider import AccessToken

        provider._access_tokens["elsewhere"] = AccessToken(
            token="elsewhere",
            client_id="c",
            scopes=["read"],
            expires_at=int(time.time() + 300),
            subject="gavin",
            resource="https://someone-else.example.org/mcp",
        )
        request = Request({"type": "http", "headers": [(b"authorization", b"Bearer elsewhere")]})
        assert anyio.run(self._backend(provider).authenticate, request) is None

    def test_the_server_turns_the_check_on(self, mcp_settings):
        server = build_mcp_server(mcp_settings)
        assert server.settings.auth is not None
        assert server.settings.auth.validate_token_resource is True

    def test_the_server_refuses_the_identity_assertion_grant(self, mcp_settings):
        # The provider has no exchange_identity_assertion, so the SDK must refuse the grant first.
        server = build_mcp_server(mcp_settings)
        assert server.settings.auth is not None
        assert server.settings.auth.identity_assertion_enabled is False

    def test_the_token_and_the_check_use_one_url(self, mcp_settings, tmp_path, monkeypatch):
        """The failure that would be invisible until nobody could connect: the resource
        stamped on a token and the resource the middleware compares it against are built from
        one string, so they cannot end up two spellings of the same URL.

        Caught by holding the provider the server actually built, rather than by building a
        second one here and hoping it matches.
        """
        built = {}
        real = mcpserver.JohomuOAuthProvider

        def capture(**kwargs):
            """Build the provider and keep it.

            Args:
                **kwargs: passed straight through

            Returns:
                JohomuOAuthProvider: the provider the server will use
            """
            built["provider"] = real(**kwargs)
            return built["provider"]

        monkeypatch.setattr(mcpserver, "JohomuOAuthProvider", capture)
        server = build_mcp_server(mcp_settings)
        assert server.settings.auth is not None
        assert str(server.settings.auth.resource_server_url) == str(built["provider"].resource_server_url)


class TestMovingToANewPublicUrl:
    """An installation whose reverse proxy now serves it at a different address.

    Renaming the project is a reason an operator may move the MCP server to a new hostname. The
    credential has to survive that: after the restart a settings change needs, the same user and
    password sign a client in at the new address and reach the server.
    """

    NEW_PUBLIC_URL = "https://johomu.example.org"

    def test_the_same_credential_signs_in_at_the_new_address(self, mcp_settings):
        old = build_mcp_server(mcp_settings)
        with TestClient(old.streamable_http_app(**app_options(mcp_settings)), base_url=MCP_PUBLIC_URL) as client:
            _full_token_flow(client)

        moved = {"mcp": {**mcp_settings["mcp"], "public_url": self.NEW_PUBLIC_URL}}
        server = build_mcp_server(moved)
        with TestClient(server.streamable_http_app(**app_options(moved)), base_url=self.NEW_PUBLIC_URL) as client:
            _client_id, tokens = _full_token_flow(client)
            response, message = _initialize(client, tokens["access_token"])
            assert response.status_code == 200, response.text
            assert message is not None
            assert message["result"]["serverInfo"]["name"] == "johomu"
