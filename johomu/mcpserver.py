"""Remote MCP server embedded in the johomu process.

Runs a Streamable-HTTP MCP server (via the official ``mcp`` SDK) inside its own
daemon thread, so Claude Desktop/Mobile can ask about collected device data. The
server binds a private interface only - TLS termination is the deploying user's
reverse proxy, whose external address is ``mcp.public_url``. Authentication is
OAuth 2.1 using the SDK's built-in authorization server: dynamic client
registration, PKCE, and token issuance are handled by the SDK; this module
supplies the storage/provider logic, the resource-owner login page (gated on
``mcp.user``/``mcp.password``), and its brute-force throttling.

OAuth client registrations and refresh tokens persist across service restarts in
a JSON state file (``mcp.state_file``; otherwise systemd's ``$STATE_DIRECTORY``,
which is ``/var/lib/johomu`` on the packaged install, and beside the
settings file when the process is run by hand) - the packaged install restarts
the service on every upgrade, and losing them breaks the Claude connector until
a human re-authenticates, which is precisely what happened while the file was
defaulting into root-owned ``/etc`` that the service user could not write. Refresh
tokens are stored as SHA-256 hashes, so the file yields no replayable token;
access tokens are short-lived and kept in memory only (a restart invalidates
them, and the client recovers silently via its refresh token).

The ``mcp`` SDK is imported only here (like ``paho-mqtt`` in johomu/mqtt.py),
keeping every other execution path importable without it.

**Every access token is stamped with this server's own resource** (RFC 8707), and the
bearer middleware refuses a token issued for anything else. Accepted limitation: a client
that asks for a *different* resource is not refused at the authorization endpoint - it is
issued a token for this resource instead. This server protects exactly one resource and
can honestly assert no other, so nothing is minted claiming to be for somebody else; and
leaving the comparison in one place, the SDK's middleware, is worth more than refusing
earlier with a second copy of the URL-matching rules that could disagree with it.

"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import threading
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse

from johomu.exceptions import ConfigError
from johomu.general import parse_mcp_bind_address, render_external, render_values, resolve_state_dir

ACCESS_TOKEN_TTL_SECONDS = 3600
REFRESH_TOKEN_TTL_SECONDS = 90 * 24 * 3600
AUTH_CODE_TTL_SECONDS = 300
LOGIN_TXN_TTL_SECONDS = 600
# After LOGIN_FAILURE_LIMIT consecutive failures from one client address, the
# login page refuses further attempts for LOGIN_LOCKOUT_SECONDS. Behind a
# reverse proxy every request carries the proxy's address, so this is
# effectively a global lockout - deliberately so for a single-user login page:
# it can't be sidestepped by rotating source addresses, and locking out the one
# real user alongside the attacker is an acceptable cost at this scale.
LOGIN_FAILURE_LIMIT = 5
LOGIN_LOCKOUT_SECONDS = 300

# Restart delay for the server thread after an unexpected crash. A flat delay
# rather than the collectors' exponential backoff: there is no remote service to
# avoid hammering, only local re-binds.
SERVER_RESTART_SECONDS = 30

# How long a rebuild waits before stopping the server it replaces: long enough for the reply to
# the call that changed the settings to go out first.
REBUILD_DELAY_SECONDS = 1.0

# How long a stopping server waits for open connections, which include each client's open
# event stream, before closing them; without a bound, a rebuild would wait for every client to
# hang up.
REBUILD_GRACE_SECONDS = 5

# The streamable-http endpoint path. Made explicit rather than left to the SDK
# default because public_url + this path is what gets configured in Claude.
MCP_HTTP_PATH = "/mcp"

_LOGIN_FORM_TEMPLATE = """<!DOCTYPE html>
<html><head><title>johomu MCP login</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body {{ font-family: system-ui, sans-serif; display: flex; justify-content: center; margin-top: 10vh; }}
form {{ display: flex; flex-direction: column; gap: 0.6em; min-width: 16em; }}
input {{ padding: 0.4em; }}
.error {{ color: #b00020; }}
</style></head><body>
<form method="post" action="/login" autocomplete="off">
<h2>johomu</h2>
{error}
<input type="hidden" name="txn" value="{txn}">
<label>Username <input type="text" name="username" autofocus></label>
<label>Password <input type="password" name="password"></label>
<button type="submit">Authorise</button>
</form></body></html>"""


def _hash_token(token):
    """Return the hex SHA-256 of a token string.

    The only form a refresh token is ever persisted in, so the state file never contains
    a replayable value.

    Args:
        token (str): token string

    Returns:
        str: the token's SHA-256 hex digest, so the token itself is never stored
    """
    return hashlib.sha256(token.encode("utf8")).hexdigest()


def _refresh_entry_expired(entry, now):
    """Return True if a persisted refresh-token entry is expired or malformed.

    A non-mapping entry, or one whose ``expires_at`` is present but not a real
    number (hand-edited state, schema drift), counts as expired - the state
    file's contract is that bad state is recoverable, and a naive
    ``entry["expires_at"] < now`` would otherwise raise ``TypeError`` on a
    string/None and break token issuance. A missing/``None`` ``expires_at`` means
    "never expires" and is honoured. ``bool`` is excluded explicitly because it
    is an ``int`` subclass and a stray ``true`` should not read as epoch 1.

    Args:
        entry (object): the persisted entry, whatever JSON decoded to - a non-mapping
            counts as expired
        now (float): current unix time

    Returns:
        bool: True when the entry has expired, or carries no usable expiry
    """
    if not isinstance(entry, dict):
        return True
    expires_at = entry.get("expires_at")
    if expires_at is None:
        return False
    if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
        return True
    return expires_at < now


class OAuthStateStore:
    """Persistent OAuth state.

    Dynamic client registrations and refresh-token hashes, saved atomically to a 0600
    JSON file on every mutation.

    Only the server thread's event loop touches an instance, but a lock guards
    save() anyway so a future second caller can't interleave partial writes.
    """

    def __init__(self, state_path):
        """Bind the store to the file its clients and refresh tokens persist in.

        Args:
            state_path (str): path of the JSON state file (created on first save)
        """
        self.state_path = state_path
        self._lock = threading.Lock()
        self.clients = {}
        self.refresh_tokens = {}
        self._load()

    def _tighten_permissions(self) -> None:
        """Best-effort: force an existing state file to owner-only (0600).

        save() writes 0600, but a file laid down out of band - a manual
        copy/restore, a backup tool - can be group/other-readable, and save()
        only corrects perms when it next mutates the file, which may be never if
        no client ever registers. The file holds client registrations and
        refresh-token hashes, so tighten on load too rather than trusting the
        next write. A chmod failure (not the owner, odd filesystem) is logged,
        not fatal.
        """
        try:
            mode = os.stat(self.state_path).st_mode
        except OSError:
            return
        if mode & 0o077:
            try:
                os.chmod(self.state_path, 0o600)
            except OSError as exc:
                logging.warning(
                    "MCP OAuth state file %r is group/other accessible and could not be tightened to 0600: %r",
                    self.state_path,
                    exc,
                )

    def _load(self) -> None:
        """Load existing state.

        A missing file is a normal first run. A corrupt one is logged and treated as
        empty - the connector re-registers and the user logs in again, which is annoying
        but recoverable - rather than preventing the whole service from starting.
        """
        self._tighten_permissions()
        try:
            with open(self.state_path, encoding="utf8") as f:
                raw = json.load(f)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            logging.warning(
                "MCP OAuth state file %r could not be read (%r) - starting with empty state; "
                "connected clients will need to re-authenticate",
                self.state_path,
                exc,
            )
            return
        if isinstance(raw, dict):
            clients = raw.get("clients")
            refresh = raw.get("refresh_tokens")
            self.clients = clients if isinstance(clients, dict) else {}
            self.refresh_tokens = refresh if isinstance(refresh, dict) else {}

    def save(self):
        """Write state atomically (temp file + rename, 0600 before content)."""
        payload = json.dumps({"clients": self.clients, "refresh_tokens": self.refresh_tokens}, indent=2)
        tmp_path = f"{self.state_path}.tmp"
        with self._lock:
            try:
                fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                # The 0o600 mode above only applies when os.open *creates* the file
                # (and is further masked by umask); a leftover tmp file from a
                # previous crash is reused with its existing, possibly broader
                # permissions, which os.replace() would then carry onto the real
                # state file. fchmod the actual fd so owner-only is guaranteed
                # regardless of how the tmp file came to exist.
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf8") as f:
                    f.write(payload)
                os.replace(tmp_path, self.state_path)
            except OSError as exc:
                # A failed save degrades to pre-persistence behaviour (state lost on
                # restart) - report it once per call, don't take the server down.
                logging.error(
                    "Could not persist MCP OAuth state to %r: %r - client registrations and "
                    "refresh tokens will not survive a restart",
                    self.state_path,
                    exc,
                )

    def prune_expired_refresh_tokens(self):
        """Drop expired refresh tokens; returns True if anything was removed.

        A malformed entry (non-mapping, or a non-numeric ``expires_at``) counts
        as expired - same recoverable-state contract as the provider's load
        paths, and pruning is the one place every entry gets touched, so a bad
        one must not be able to break token issuance (see _refresh_entry_expired).

        Returns:
            bool: True when at least one token was pruned, so the caller knows to persist
        """
        now = time.time()
        expired = [key for key, entry in self.refresh_tokens.items() if _refresh_entry_expired(entry, now)]
        for key in expired:
            del self.refresh_tokens[key]
        return bool(expired)


class LoginThrottle:
    """Track consecutive login failures per client address and lock out on the limit.

    See the constants above for why per-address is effectively global behind a reverse
    proxy, and why that is the intended behaviour rather than a limitation.
    """

    def __init__(self, limit=LOGIN_FAILURE_LIMIT, lockout_seconds=LOGIN_LOCKOUT_SECONDS):
        """Build a throttle over consecutive login failures per client address.

        Args:
            limit (int): Consecutive failures from one address before it is refused.
            lockout_seconds (int): How long a refused address stays refused.
        """
        self.limit = limit
        self.lockout_seconds = lockout_seconds
        self._failures = {}

    def locked_out(self, address):
        """Return the remaining lockout seconds for an address (0 if allowed).

        Args:
            address (str): the client address to check

        Returns:
            int: seconds still to wait, 0 when the address is not locked out
        """
        entry = self._failures.get(address)
        if not entry:
            return 0
        count, last_failure = entry
        if count < self.limit:
            return 0
        remaining = self.lockout_seconds - (time.time() - last_failure)
        if remaining <= 0:
            del self._failures[address]
            return 0
        return remaining

    def record_failure(self, address):
        """Record a failed attempt; returns the new consecutive-failure count.

        Args:
            address (str): the client address that failed

        Returns:
            int: the consecutive failure count for that address
        """
        count = self._failures.get(address, (0, 0.0))[0] + 1
        self._failures[address] = (count, time.time())
        return count

    def record_success(self, address):
        """Clear the failure history for an address after a successful login.

        Args:
            address (str): the client address that succeeded
        """
        self._failures.pop(address, None)


def resolve_state_path(settings, settings_file=None):
    """Return the OAuth state file path.

    ``mcp.state_file`` if set; otherwise systemd's ``$STATE_DIRECTORY`` when the process is
    running under a unit that declares one, and only then beside the settings file.

    The previous wording claimed the settings directory was "the one location the packaged
    service's sandbox guarantees writable", which was the mistaken assumption behind a real
    bug: ``ReadWritePaths=`` lifts systemd's own restriction but ordinary POSIX permissions
    still apply, and ``/etc/johomu`` is root-owned while the service runs as
    ``johomu``. Nothing there was ever writable by it, so the state never persisted.

    Args:
        settings (dict): parsed settings dictionary
        settings_file (str or None): the settings path the process was started with, used to anchor the default; None
            means the project-root default

    Returns:
        str: the path the OAuth state file is read from and written to
    """
    configured = (settings.get("mcp") or {}).get("state_file")
    if isinstance(configured, str) and configured.strip():
        return configured
    # Under systemd, the unit's StateDirectory=. This is where the file belongs: OAuth client
    # registrations and refresh tokens are runtime state, not configuration, and /etc is not
    # writable by the service user - which is exactly how this broke. The packaged service ran
    # as johomu while postinst left /etc/johomu root-owned 755, so creating the
    # file (and the .tmp the atomic write needs alongside it) failed with PermissionError on
    # every save. The error was logged, persistence silently degraded to nothing, and a
    # connected MCP client had to re-authorize after every restart - noticed only at upgrades,
    # because that is when the service restarts.
    #
    # Read from the environment rather than hardcoded, the same shape as
    # apply_credential_substitution()'s CREDENTIALS_DIRECTORY: systemd sets it only for a unit
    # that declares the directory, so a source checkout or a screen session - which this
    # project treats as equally first-class - finds it unset and keeps the historical location
    # beside settings.yaml, writable by whoever is running the process. No new configuration,
    # and no behaviour change off systemd.
    #
    return os.path.join(resolve_state_dir(settings_file), "mcp-oauth-state.json")


def _transport_security_settings(public_url):
    """Build the DNS-rebinding allowlists for the configured public URL.

    Keeps the SDK's DNS-rebinding protection enabled, but allowlists the public
    hostname: behind the reverse proxy every request arrives with the public Host
    header, which the SDK's localhost-only default would reject.

    Args:
        public_url (str): the external HTTPS address, trailing slash already stripped

    Returns:
        mcp.server.transport_security.TransportSecuritySettings: transport security settings for the streamable-http app
    """
    from mcp.server.transport_security import TransportSecuritySettings

    # netloc is the exact Host header a reverse-proxied request carries (including
    # any explicit port); hostname is the port-less form used for the any-port
    # wildcard entries - conflating the two would produce a malformed
    # "host:port:*" allowlist entry whenever public_url carries a port. hostname
    # also strips the brackets from an IPv6 literal, which Host/Origin syntax
    # requires - re-add them, or the derived entries would be malformed again.
    parsed_public = urlparse(public_url)
    public_host = parsed_public.netloc
    public_hostname = parsed_public.hostname or public_host
    if ":" in public_hostname:
        public_hostname = f"[{public_hostname}]"
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[public_host, f"{public_hostname}:*", "127.0.0.1:*", "localhost:*", "[::1]:*"],
        allowed_origins=[
            f"https://{public_host}",
            f"https://{public_hostname}",
            "http://127.0.0.1:*",
            "http://localhost:*",
        ],
    )


def app_options(settings):  # noqa: DOC502 - ConfigError propagates from parse_mcp_bind_address, not raised here
    """Build the keyword arguments for ``MCPServer.streamable_http_app()``.

    The single canonical source of the transport options, because mcp 2.x takes
    them per-app/per-run rather than on the server constructor as 1.x did.
    Calling ``streamable_http_app()`` without them silently falls back to the
    SDK's localhost-only DNS-rebinding default, which rejects every
    reverse-proxied request - so every call site derives them from here.

    Args:
        settings (dict): parsed settings dictionary (validated, post-substitution)

    Returns:
        dict: keyword arguments accepted by ``streamable_http_app()``

    Raises:
        ConfigError: if ``mcp.bind_address`` is unusable
    """
    host, _ = parse_mcp_bind_address((settings.get("mcp") or {}).get("bind_address"))
    public_url = settings["mcp"]["public_url"].strip().rstrip("/")
    return {
        "host": host,
        "streamable_http_path": MCP_HTTP_PATH,
        "transport_security": _transport_security_settings(public_url),
    }


def run_options(settings):  # noqa: DOC502 - ConfigError propagates from parse_mcp_bind_address, not raised here
    """Build the keyword arguments for ``MCPServer.run(transport="streamable-http")``.

    The app options plus the bind port, which only the run path needs.

    Args:
        settings (dict): parsed settings dictionary (validated, post-substitution)

    Returns:
        dict: keyword arguments accepted by ``run()`` for the streamable-http transport

    Raises:
        ConfigError: if ``mcp.bind_address`` is unusable
    """
    _, port = parse_mcp_bind_address((settings.get("mcp") or {}).get("bind_address"))
    return {**app_options(settings), "port": port}


def build_mcp_server(settings, settings_file=None, supervisor=None, provider=None, pool=None):
    """Construct the MCPServer application for the given settings.

    Everything SDK-related is imported here, not at module level - see the
    module docstring. Raises ConfigError for anything that makes the server
    unbuildable (missing SDK, incoherent settings), which the caller treats as
    fatal-not-retryable, same contract as every other ConfigError.

    The transport options (bind host/port, endpoint path, DNS-rebinding
    allowlists) are deliberately *not* set here: mcp 2.x takes them on
    ``run()``/``streamable_http_app()`` instead of the constructor. See
    ``app_options()``/``run_options()``.

    Args:
        settings (dict): parsed settings dictionary (validated, post-substitution)
        settings_file (str or None): settings path, for anchoring the default state file
        supervisor (Supervisor or None): the running control supervisor, where there is
            one, so the control tools can say whether a control's process is up. Passed in
            rather than looked up: it runs in a thread of this same process, and None is a
            third answer rather than "nothing is running"
        provider (JohomuOAuthProvider or None): the OAuth provider of the server this one
            replaces, so its access tokens and login throttle carry over; None makes one
        pool (WorkerPool or None): the collectors' pool, through which a change to the
            collector settings is applied; None where they do not run in one

    Returns:
        mcp.server.mcpserver.MCPServer: a configured MCPServer instance

    Raises:
        ConfigError: if the mcp SDK is unavailable or settings are unusable
    """
    try:
        from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
        from mcp.server.mcpserver import MCPServer
        from starlette.requests import Request
        from starlette.responses import HTMLResponse, RedirectResponse, Response
    except ImportError as exc:
        raise ConfigError(
            f"The MCP server is enabled but the 'mcp' package could not be imported ({render_external(exc)}). "
            "On a source checkout, run: uv sync"
        ) from exc

    mcp_settings = settings["mcp"]
    public_url = mcp_settings["public_url"].strip().rstrip("/")
    state_path = resolve_state_path(settings, settings_file)

    # Computed once and used for both the token's own resource and the value the bearer
    # middleware checks it against. Two spellings of the same URL would mean the server
    # refusing every token it had itself issued.
    resource_server_url = f"{public_url}{MCP_HTTP_PATH}"

    if provider is None:
        provider = JohomuOAuthProvider(
            public_url=public_url,
            expected_user=mcp_settings["user"],
            expected_password=mcp_settings["password"],
            state_store=OAuthStateStore(state_path),
            resource_server_url=resource_server_url,
        )

    server = MCPServer(
        name="johomu",
        instructions=(
            "Query the current and historical state of the smart-home and energy devices "
            "this johomu installation collects data from, and the history of its "
            "control loops."
        ),
        # Structurally short of the protocol's exchange_identity_assertion only: the SDK refuses that
        # grant before reaching the provider while identity_assertion_enabled is off, as it is below.
        auth_server_provider=provider,  # pyright: ignore[reportArgumentType] - see above; the SDK is imported lazily, so the class cannot subclass its protocol
        auth=AuthSettings(
            issuer_url=public_url,
            resource_server_url=resource_server_url,  # pyright: ignore[reportArgumentType] - pydantic validates the string into its URL type
            # A bearer token is accepted only where it was issued for this resource. Off by
            # omission until now, which the SDK warns about and 3.0 changes: it becomes the
            # default wherever resource_server_url is set. Turning it on without stamping
            # the resource on issued tokens - which is where this stood - would refuse every
            # token the server had minted, so the two changes are one change.
            validate_token_resource=True,
            # Stated rather than left to the default: the provider has no exchange_identity_assertion,
            # so a JWT-bearer grant reaching it would fail as a crash rather than a refusal.
            identity_assertion_enabled=False,
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
        ),
    )

    @server.custom_route("/login", methods=["GET"])
    async def login_form(request: Request) -> Response:
        txn_id = request.query_params.get("txn", "")
        if not provider.transaction_valid(txn_id):
            return HTMLResponse("<h1>Login link expired</h1><p>Restart the connection from Claude.</p>", 400)
        return HTMLResponse(_LOGIN_FORM_TEMPLATE.format(txn=html.escape(txn_id), error=""))

    @server.custom_route("/login", methods=["POST"])
    async def login_submit(request: Request) -> Response:
        address = request.client.host if request.client else "unknown"
        remaining = provider.throttle.locked_out(address)
        if remaining:
            logging.warning("MCP login attempt from %s rejected: locked out for %.0fs more", address, remaining)
            return HTMLResponse(
                "<h1>Too many failed attempts</h1><p>Try again later.</p>",
                429,
                headers={"Retry-After": str(int(remaining) + 1)},
            )
        form = await request.form()
        txn_id = str(form.get("txn", ""))
        if not provider.transaction_valid(txn_id):
            return HTMLResponse("<h1>Login link expired</h1><p>Restart the connection from Claude.</p>", 400)
        username = str(form.get("username", ""))
        password = str(form.get("password", ""))
        if provider.check_credentials(username, password):
            provider.throttle.record_success(address)
            redirect_url = provider.complete_authorization(txn_id, subject=username)
            return RedirectResponse(redirect_url, status_code=302)
        failures = provider.throttle.record_failure(address)
        # The submitted username is attacker-controlled, so it stays out of the
        # WARNING line (log-injection/noise, and it's a would-be credential):
        # address + failure count are what matter for alerting on an attack. The
        # username goes to DEBUG via %r, which escapes control characters, for
        # the rare case an operator is debugging their own failed login.
        logging.warning(
            "Failed MCP login attempt from %s (consecutive failure %d of %d before lockout)",
            address,
            failures,
            LOGIN_FAILURE_LIMIT,
        )
        logging.debug("Failed MCP login username: %r", username)
        error_html = '<p class="error">Wrong username or password.</p>'
        return HTMLResponse(_LOGIN_FORM_TEMPLATE.format(txn=html.escape(txn_id), error=error_html), 401)

    # Read-only tools (list sources / list fields / query history / current state
    # / documentation), the matching read resources, and the read prompts, always
    # registered. The control_device prompt and the device-write tools are only
    # registered when a source is opted in via <source>.mcp_read_write - when none
    # is, neither appears on the server at all (least privilege).
    from johomu.mcp_collectors import register_collector_tools
    from johomu.mcp_controls import register_control_tools
    from johomu.mcp_dashboards import register_dashboard_tools
    from johomu.mcp_prompts import register_prompts
    from johomu.mcp_read import register_read_tools
    from johomu.mcp_resources import register_resources
    from johomu.mcp_write import register_write_tools, writable_enabled_sources

    # Compute the write-enabled source list once (constructing a handler per
    # source) and share it - both the control_device prompt and the write tools
    # gate on it, so recomputing would double that per-source work at startup.
    enabled_sources = writable_enabled_sources(settings, settings_file)

    register_read_tools(server, settings, settings_file)
    register_dashboard_tools(server, settings, settings_file)
    register_resources(server, settings, settings_file)
    register_prompts(server, settings, settings_file, enabled_sources=enabled_sources)
    register_write_tools(server, settings, settings_file, enabled_sources=enabled_sources)
    register_control_tools(server, settings, settings_file, supervisor=supervisor)
    register_collector_tools(server, settings, settings_file, pool=pool)

    server.johomu_provider = provider  # pyright: ignore[reportAttributeAccessIssue] - kept for the server that replaces this one
    return server


class JohomuOAuthProvider:
    """OAuthAuthorizationServerProvider for the single-user resource-owner model.

    One configured user and password, clients registered dynamically by Claude, and
    tokens issued by this process.

    The SDK's token endpoint performs PKCE verification, expiry checks, and
    client/redirect binding itself - this class only stores, loads, and issues.
    """

    def __init__(self, public_url, expected_user, expected_password, state_store, resource_server_url):
        """Bind the provider to the URL it issues against and the single account it accepts.

        Args:
            public_url (str): external https URL (no trailing slash) the login page and redirects are built against
            expected_user (str): the configured mcp.user
            expected_password (str): the configured mcp.password
            state_store (OAuthStateStore): persistence for clients and refresh tokens
            resource_server_url (str): the protected resource these tokens are for, which is
                stamped on every access token. Passed in rather than rebuilt here so that it
                and the value the bearer middleware compares against are one string: two
                spellings of the same URL would refuse every token the server had issued
        """
        self.public_url = public_url
        self.resource_server_url = resource_server_url
        self._expected_user = expected_user
        self._expected_password = expected_password
        self.state = state_store
        self.throttle = LoginThrottle()
        # Short-lived, in-memory only: login transactions, auth codes, access tokens.
        self._transactions = {}
        self._auth_codes = {}
        self._access_tokens = {}

    # -- login-page support (called from the custom routes) --

    def check_credentials(self, username, password):
        """Constant-time comparison of both halves of the login.

        Args:
            username (str): the submitted username
            password (str): the submitted password

        Returns:
            bool: True only when both match, compared so that neither comparison short-circuits
        """
        user_ok = hmac.compare_digest(username.encode("utf8"), self._expected_user.encode("utf8"))
        password_ok = hmac.compare_digest(password.encode("utf8"), self._expected_password.encode("utf8"))
        return user_ok and password_ok

    def transaction_valid(self, txn_id):
        """Return True if a login transaction exists and hasn't expired.

        Args:
            txn_id (str): the login transaction id from the form

        Returns:
            bool: True when the transaction exists and has not expired
        """
        entry = self._transactions.get(txn_id)
        if not entry:
            return False
        if time.time() - entry["created_at"] > LOGIN_TXN_TTL_SECONDS:
            del self._transactions[txn_id]
            return False
        return True

    def complete_authorization(self, txn_id, subject):
        """Consume a login transaction after successful authentication.

        Mints the authorization code and returns the client redirect URL carrying it.

        Args:
            txn_id (str): the (validated) transaction id from the login form
            subject (str): the authenticated username, propagated to issued tokens

        Returns:
            str: the redirect URI to send the user agent to
        """
        from mcp.server.auth.provider import AuthorizationCode, construct_redirect_uri

        entry = self._transactions.pop(txn_id)
        params = entry["params"]
        code = secrets.token_urlsafe(32)
        self._prune_auth_codes()
        self._auth_codes[code] = AuthorizationCode(
            code=code,
            scopes=params.scopes or [],
            expires_at=time.time() + AUTH_CODE_TTL_SECONDS,
            client_id=entry["client_id"],
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
            subject=subject,
        )
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    # -- OAuthAuthorizationServerProvider protocol --

    async def get_client(self, client_id):
        """Look up a dynamically-registered client in the persisted store.

        A malformed persisted entry (hand-edited file, an older/newer schema) is
        dropped and treated as an unknown client rather than raised - the state
        file's whole contract is that bad state is recoverable (the connector
        just re-registers), never something that breaks requests.

        Args:
            client_id (str): the client id to look up

        Returns:
            OAuthClientInformationFull or None: the registered client, or None if unknown
        """
        from mcp.shared.auth import OAuthClientInformationFull
        from pydantic import ValidationError

        raw = self.state.clients.get(client_id)
        if raw is None:
            return None
        try:
            return OAuthClientInformationFull.model_validate(raw)
        except ValidationError as exc:
            logging.warning(
                "Dropping malformed MCP OAuth client entry %r from %r: %r",
                client_id,
                self.state.state_path,
                exc,
            )
            del self.state.clients[client_id]
            self.state.save()
            return None

    async def register_client(self, client_info):
        """Persist a dynamic client registration (RFC 7591, initiated by Claude).

        Args:
            client_info (OAuthClientInformationFull): the client registration to store
        """
        self.state.clients[client_info.client_id] = client_info.model_dump(mode="json")
        self.state.save()
        logging.info("MCP OAuth client registered: %s (%s)", client_info.client_id, client_info.client_name)

    async def authorize(self, client, params):
        """Start the resource-owner login.

        Stashes the request as a single-use transaction and sends the browser to the
        login page.

        Args:
            client (OAuthClientInformationFull): the registered client making the request
            params (AuthorizationParams): the authorization request parameters

        Returns:
            str: the login URL to redirect the user agent to
        """
        txn_id = secrets.token_urlsafe(32)
        self._prune_transactions()
        self._transactions[txn_id] = {
            "client_id": client.client_id,
            "params": params,
            "created_at": time.time(),
        }
        return f"{self.public_url}/login?txn={txn_id}"

    async def load_authorization_code(self, client, authorization_code):
        """Return a stored auth code; the SDK checks client binding and expiry.

        Args:
            client (OAuthClientInformationFull): the registered client making the request
            authorization_code (str): the code as presented by the client

        Returns:
            AuthorizationCode or None: the stored code, or None if unknown or already used
        """
        return self._auth_codes.get(authorization_code)

    async def exchange_authorization_code(self, client, authorization_code):
        """Single-use exchange of an auth code for a fresh token pair.

        Args:
            client (OAuthClientInformationFull): the registered client making the request
            authorization_code (AuthorizationCode): the code being redeemed

        Returns:
            OAuthToken: a fresh access and refresh token pair
        """
        self._auth_codes.pop(authorization_code.code, None)
        return self._issue_tokens(client, authorization_code.scopes, authorization_code.subject)

    async def load_refresh_token(self, client, refresh_token):
        """Look a refresh token up by hash in the persisted store.

        Same recoverable-state contract as get_client(): a malformed entry is
        dropped and treated as an invalid token (the client falls back to a full
        re-authorization), never raised into the token endpoint.

        Args:
            client (OAuthClientInformationFull): the registered client making the request
            refresh_token (str): the token as presented by the client

        Returns:
            RefreshToken or None: the stored token, or None if unknown or expired
        """
        from mcp.server.auth.provider import RefreshToken

        token_hash = _hash_token(refresh_token)
        entry = self.state.refresh_tokens.get(token_hash)
        if entry is None:
            return None
        if not isinstance(entry, dict) or not entry.get("client_id"):
            logging.warning("Dropping malformed MCP OAuth refresh-token entry from %s", self.state.state_path)
            del self.state.refresh_tokens[token_hash]
            self.state.save()
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=entry["client_id"],
            scopes=entry.get("scopes", []),
            expires_at=entry.get("expires_at"),
            subject=entry.get("subject"),
        )

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        """Rotate: revoke the presented refresh token, issue a fresh pair.

        Args:
            client (OAuthClientInformationFull): the registered client making the request
            refresh_token (RefreshToken): the token being redeemed
            scopes (list): the scopes requested, or empty to keep the token's own

        Returns:
            OAuthToken: a fresh access and refresh token pair
        """
        self.state.refresh_tokens.pop(_hash_token(refresh_token.token), None)
        return self._issue_tokens(client, scopes or refresh_token.scopes, refresh_token.subject)

    async def load_access_token(self, token):
        """Return a live in-memory access token, dropping it if expired.

        Args:
            token (str): the bearer token from the request

        Returns:
            AccessToken or None: the token's record, or None if unknown or expired
        """
        access = self._access_tokens.get(token)
        if access is None:
            return None
        if access.expires_at and access.expires_at < time.time():
            del self._access_tokens[token]
            return None
        return access

    async def revoke_token(self, token):
        """Revoke either token type; unknown tokens are a silent no-op per spec.

        The token string is read via getattr with the value itself as fallback,
        so a raw-string token (or any future representation without a .token
        attribute) revokes cleanly instead of raising AttributeError into the
        revocation endpoint.

        Args:
            token (AccessToken or RefreshToken): the token record to revoke
        """
        from mcp.server.auth.provider import RefreshToken

        token_str = getattr(token, "token", token)
        if isinstance(token, RefreshToken):
            if self.state.refresh_tokens.pop(_hash_token(token_str), None) is not None:
                self.state.save()
        else:
            self._access_tokens.pop(token_str, None)

    # -- internals --

    def _issue_tokens(self, client, scopes, subject):
        """Mint an access token (memory) and refresh token (persisted as a hash).

        Args:
            client (OAuthClientInformationFull): the registered client making the request
            scopes (list): the scopes to grant
            subject (str): the authenticated user the tokens are issued for

        Returns:
            OAuthToken: the issued access and refresh token pair
        """
        from mcp.server.auth.provider import AccessToken
        from mcp.shared.auth import OAuthToken

        access_token = secrets.token_urlsafe(32)
        refresh_token = secrets.token_urlsafe(48)
        now = time.time()
        self._prune_access_tokens()
        self._access_tokens[access_token] = AccessToken(
            token=access_token,
            client_id=client.client_id,
            scopes=scopes,
            expires_at=int(now + ACCESS_TOKEN_TTL_SECONDS),
            subject=subject,
            # The RFC 8707 resource indicator: which protected resource this token is for.
            # Always this server, because this server protects exactly one resource and can
            # honestly assert no other. A client that asked for a different one is not
            # refused here and is issued a token for this resource instead - see the
            # accepted limitation in the module docstring.
            resource=self.resource_server_url,
        )
        self.state.prune_expired_refresh_tokens()
        self.state.refresh_tokens[_hash_token(refresh_token)] = {
            "client_id": client.client_id,
            "scopes": scopes,
            "expires_at": int(now + REFRESH_TOKEN_TTL_SECONDS),
            "subject": subject,
        }
        self.state.save()
        return OAuthToken(
            access_token=access_token,
            expires_in=ACCESS_TOKEN_TTL_SECONDS,
            scope=" ".join(scopes) if scopes else None,
            refresh_token=refresh_token,
        )

    def _prune_transactions(self):
        """Drop expired login transactions.

        Bounds the dict against drive-by /authorize requests that never complete a
        login.
        """
        cutoff = time.time() - LOGIN_TXN_TTL_SECONDS
        expired = [key for key, entry in self._transactions.items() if entry["created_at"] < cutoff]
        for key in expired:
            del self._transactions[key]

    def _prune_access_tokens(self):
        """Drop expired access tokens so the in-memory dict stays bounded."""
        now = time.time()
        expired = [key for key, tok in self._access_tokens.items() if tok.expires_at and tok.expires_at < now]
        for key in expired:
            del self._access_tokens[key]

    def _prune_auth_codes(self):
        """Drop expired authorization codes so the in-memory dict stays bounded.

        The SDK enforces code expiry at exchange time regardless; this only stops
        a client that repeatedly completes /login but never calls /token from
        growing the dict without bound. Called when a new code is minted.
        """
        now = time.time()
        expired = [key for key, auth_code in self._auth_codes.items() if auth_code.expires_at < now]
        for key in expired:
            del self._auth_codes[key]


class LiveSettings(Mapping):
    """The merged settings as they are now, for the MCP server's tools to read.

    The tools are registered once, with the settings they read on each call; this lets those
    follow a change to the collector settings without registering anything again.
    :meth:`replace` swaps the reference, never the contents, so one lookup sees one generation;
    a caller reading several keys that must agree takes :meth:`snapshot` first, since a swap
    can fall between two lookups.
    """

    def __init__(self, settings):
        """Start from the settings the service started with.

        Args:
            settings (dict): the merged settings
        """
        self._current = settings

    def replace(self, settings) -> None:
        """Make new settings the ones read from now on.

        Args:
            settings (dict): the merged settings, as just applied
        """
        self._current = settings

    def snapshot(self):
        """Return the settings as they are now, as one generation that later swaps leave alone.

        Returns:
            dict: the merged settings
        """
        return self._current

    def __getitem__(self, key):
        """Return one top-level setting.

        Args:
            key (str): the setting

        Returns:
            object: its value
        """
        return self._current[key]

    def __iter__(self):
        """Iterate over the top-level settings.

        Returns:
            collections.abc.Iterator: their names
        """
        return iter(self._current)

    def __len__(self):
        """Count the top-level settings.

        Returns:
            int: how many
        """
        return len(self._current)


def advertised_surface(server):
    """Return the names of everything a server offers a client.

    Args:
        server (mcp.server.mcpserver.MCPServer): the server

    Returns:
        dict: the sorted names of its ``tools``, ``resources``, ``templates`` and ``prompts``
    """
    import anyio

    async def gather():
        return {
            "tools": sorted(tool.name for tool in await server.list_tools()),
            "resources": sorted(str(resource.uri) for resource in await server.list_resources()),
            "templates": sorted(template.uri_template for template in await server.list_resource_templates()),
            "prompts": sorted(prompt.name for prompt in await server.list_prompts()),
        }

    return anyio.run(gather)


class _HeldLogs(logging.Filter):
    """Hold back what this thread logs through the root logger, to be released or dropped later.

    Only this thread's records, so the collectors and the server carry on logging as usual.
    """

    def __init__(self):
        """Hold nothing yet."""
        super().__init__()
        self._thread = threading.get_ident()
        self._records = []

    def filter(self, record):
        """Keep this thread's records back, and let every other thread's through.

        Args:
            record (logging.LogRecord): the record

        Returns:
            bool: False for a record held back
        """
        if record.thread != self._thread:
            return True
        self._records.append(record)
        return False

    def __enter__(self):
        """Start holding.

        Returns:
            _HeldLogs: this filter, to release later
        """
        logging.getLogger().addFilter(self)
        return self

    def __exit__(self, *exc_info):
        """Stop holding; what is held stays held until released.

        Args:
            *exc_info (object): the exception, if one is leaving the block
        """
        logging.getLogger().removeFilter(self)

    def release(self) -> None:
        """Stop holding, and log what was held as it would have been.

        The filter comes off first: released inside the block, as on a failed build, the
        records would otherwise be caught again by this filter as they are handled.
        """
        logging.getLogger().removeFilter(self)
        records, self._records = self._records, []
        for record in records:
            logging.getLogger().handle(record)


class McpServerRunner:
    """Run the MCP server, and build it again when changed settings change what it offers.

    Tools, resources and prompts are registered when the server is built, and which there are
    depends on the collector settings: a source's resources and write tools exist only while it
    is listed.  A change that alters the list is served by building a new server and stopping
    the old one, which drops client sessions; a client fetches the list again as it reconnects.
    A change that alters nothing offered is read through :class:`LiveSettings` and keeps every
    session.  The OAuth provider carries over, so a reconnecting client's tokens still work.
    """

    def __init__(self, settings, settings_file=None, supervisor=None, pool=None):
        """Prepare to serve, without starting.

        Args:
            settings (dict): the merged settings the service started with
            settings_file (str or None): settings path, threaded through for the state file default
            supervisor (Supervisor or None): the running control supervisor, where there is one
            pool (WorkerPool or None): the collectors' pool, where they run in one; the runner
                follows its reloads
        """
        self.settings = LiveSettings(settings)
        self.settings_file = settings_file
        self.supervisor = supervisor
        self.pool = pool
        self._lock = threading.Lock()
        # Typed loosely because the SDK and uvicorn are imported lazily: see the module docstring.
        self._server: Any = None
        self._next: Any = None
        self._uvicorn: Any = None
        if pool is not None:
            pool.subscribe(self.on_reload)

    def _build(self):
        """Build a server from the settings as they now are.

        Returns:
            mcp.server.mcpserver.MCPServer: the server
        """
        provider = getattr(self._server, "johomu_provider", None)
        return build_mcp_server(
            self.settings, self.settings_file, supervisor=self.supervisor, provider=provider, pool=self.pool
        )

    def serve_once(self):
        """Serve one server until it stops.

        Returns:
            bool: True where it stopped to be replaced, False where it stopped on its own
        """
        import anyio
        import uvicorn

        with self._lock:
            server, self._next = self._next, None
        if server is None:
            server = self._build()
        host, port = parse_mcp_bind_address((self.settings.get("mcp") or {}).get("bind_address"))
        # As MCPServer.run(transport="streamable-http") serves it, but with the uvicorn server in
        # hand, so that a rebuild can stop it.
        app = server.streamable_http_app(**app_options(self.settings))
        config = uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level=server.settings.log_level.lower(),
            timeout_graceful_shutdown=REBUILD_GRACE_SECONDS,
        )
        running = uvicorn.Server(config)
        with self._lock:
            self._server, self._uvicorn = server, running
        logging.info("MCP server listening on %s:%s (public URL %s)", host, port, self.settings["mcp"]["public_url"])
        anyio.run(running.serve)
        with self._lock:
            return self._next is not None

    def on_reload(self, previous, settings):
        """Follow an applied reload of the collector settings.

        Args:
            previous (dict or None): the settings before
            settings (dict): the settings now

        Returns:
            str or None: a note for the caller where the server is being rebuilt

        Raises:
            Exception: building the candidate failed, re-raised for the pool to log after what
                the build logged is released
        """
        del previous  # what is compared is what the servers offer, not the settings
        self.settings.replace(settings)
        with self._lock:
            # A replacement already waiting is what this one would replace, so compare with it.
            current = self._next or self._server
        if current is None:
            return None
        # Built on every reload rather than only when sources: changes: what is offered also
        # follows settings such as a forecast's forecast_hours or octopus.charging_slots, and a
        # shortcut that names the settings that matter goes stale when one more starts to.  What
        # building logs describes the candidate, so it is held back unless the candidate is used.
        with _HeldLogs() as held:
            try:
                candidate = self._build()
            except Exception:
                # What it logged on the way may be what explains the failure.
                held.release()
                raise
        before, after = advertised_surface(current), advertised_surface(candidate)
        if before == after:
            return None
        held.release()
        with self._lock:
            self._next = candidate
        timer = threading.Timer(REBUILD_DELAY_SECONDS, self._stop_current)
        timer.daemon = True
        timer.start()
        changed = sorted(
            {name for kind in after for name in set(after[kind]) ^ set(before[kind])},
        )
        logging.info(
            "MCP server rebuilding, as the collector settings change what it offers: %s", render_values(changed)
        )
        return (
            f"what the MCP server offers changes ({render_values(changed)}), so it restarts in "
            f"{REBUILD_DELAY_SECONDS:.0f}s and this session ends: reconnect to see what it now offers"
        )

    def _stop_current(self) -> None:
        """Ask the server being served to stop, so that the one built to replace it starts.

        Only while a replacement is waiting: two changes close together each schedule a stop, and
        the second must not stop the server that has just replaced the first.
        """
        with self._lock:
            running = self._uvicorn if self._next is not None else None
        if running is not None:
            running.should_exit = True


def start_mcp_server_thread(settings, settings_file=None, supervisor=None, pool=None):
    """Start the MCP server in a daemon thread and return the thread.

    Config-shaped failures (ConfigError from build_mcp_server) are logged as
    critical and not retried - matching the collectors' contract - but they do
    not take the collection process down: the collectors keep running. Anything
    else (a bind failure, a crash inside the SDK) is logged and retried after a
    flat delay, since the server exiting means nobody can query it.  A server
    stopped to be replaced by one built from changed settings starts again at once.

    Args:
        settings (dict): parsed settings dictionary (validated)
        settings_file (str or None): settings path, threaded through for the state file default
        supervisor (Supervisor or None): the running control supervisor, where there is one
        pool (WorkerPool or None): the collectors' pool, where they run in one

    Returns:
        threading.Thread: the started daemon thread running the server
    """
    runner = McpServerRunner(settings, settings_file, supervisor=supervisor, pool=pool)

    def server_worker():
        while True:
            try:
                if runner.serve_once():
                    continue
                logging.error("MCP server exited unexpectedly; restarting in %ss", SERVER_RESTART_SECONDS)
            except ConfigError as exc:
                logging.critical("MCP server cannot start and will not be retried: %r", exc)
                return
            except Exception as exc:  # pylint: disable=broad-exception-caught
                logging.error("MCP server failed: %r. Restarting in %ss.", exc, SERVER_RESTART_SECONDS)
            time.sleep(SERVER_RESTART_SECONDS)

    thread = threading.Thread(target=server_worker, name="mcp-server", daemon=True)
    thread.start()
    return thread
