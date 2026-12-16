#!/bin/bash
# Scenario tests for the .rpm: what a user's system does when it is installed, upgraded, removed
# and installed again, with the service running under systemd.
#
# DESTRUCTIVE: installs and removes the package, creates the service user, and runs the service.
# Run it only on a disposable system, as root and with systemd running: test-in-container.sh
# makes one.
#
# Usage: test-packaging.sh NEW.rpm OLDER.rpm [KEY.asc]
#   OLDER.rpm  a build of a lower version, to upgrade from
#   KEY.asc    the public key both are signed with; checks they are refused without it.  Left
#              out for an unsigned local build.
set -euo pipefail

NEW="$(realpath "${1:?usage: test-packaging.sh NEW.rpm OLDER.rpm [KEY.asc]}")"
OLDER="$(realpath "${2:?usage: test-packaging.sh NEW.rpm OLDER.rpm [KEY.asc]}")"
KEY="${3:+$(realpath "$3")}"
SETTINGS=/etc/johomu/settings.yaml
COLLECTORS=/var/lib/johomu/collectors.yaml
CREDSTORE=/etc/johomu/credstore.encrypted

[ "$(id -u)" = 0 ] || { echo "must run as root, on a DISPOSABLE system" >&2; exit 1; }
[ -d /run/systemd/system ] || { echo "systemd is not running here, so nothing about the service could be tested" >&2; exit 1; }

pass() { echo "PASS: $*"; }
fail() {
    echo "FAIL: $*" >&2
    {
        echo "--- the last command's output"
        cat /tmp/last-output 2>/dev/null || true
        echo "--- the service"
        systemctl status --no-pager --full johomu 2>&1 || true
        journalctl -u johomu --no-pager -n 60 2>&1 || true
    } >&2
    exit 1
}
# Keeps a command's output for fail, which is the only time it is of interest.
quietly() { "$@" >/tmp/last-output 2>&1; }
# $1 = a description, then a command that has to succeed within 30 seconds.
wait_for() {
    local what="$1"
    shift
    for _ in $(seq 1 60); do
        if "$@" >/dev/null 2>&1; then return 0; fi
        sleep 0.5
    done
    fail "$what did not happen within 30 seconds"
}
version_of() { rpm -qp --nosignature --qf '%{VERSION}' "$1"; }
# As Python, and so johomu --version, writes it: 8.0.1rc1 for rpm's 8.0.1~rc1, 8.0.1.dev1 for
# 8.0.1~dev1.
python_version_of() { version_of "$1" | sed 's/~dev/.dev/; s/~//'; }
main_pid() { systemctl show -p MainPID --value johomu; }
mcp_answers() { (exec 3<>/dev/tcp/127.0.0.1/8420); }
fingerprints() { sha256sum "$SETTINGS" "$COLLECTORS" "$CREDSTORE"/*.cred; stat -c '%n %a %U:%G' "$SETTINGS" "$COLLECTORS" "$CREDSTORE"; }
# rpm compares every file it installed with what is there: contents, mode, owner and links.
assert_intact() { quietly rpm -V johomu || fail "$1: the installed files are not the ones the package holds"; }

echo "=== $(. /etc/os-release && echo "$PRETTY_NAME"), $(uname -m), $(rpm --version), $(/usr/bin/python3 --version 2>/dev/null || echo 'no python3 yet') ==="
[ "$(rpm --eval "%{lua: print(rpm.vercmp('$(version_of "$OLDER")', '$(version_of "$NEW")'))}")" = -1 ] \
    || fail "test setup: $(version_of "$OLDER") does not sort before $(version_of "$NEW")"

# As the README has a user install a downloaded file.  By default dnf does not check one.
install=(dnf install -y)
if [ -n "$KEY" ]; then
    install+=(--setopt=localpkg_gpgcheck=1)
    echo "=== scenario: the signature ==="
    # Enforced here, because whether rpm does so by default depends on the distribution.
    enforce=(--define '_pkgverify_level all')
    if quietly rpm -i --nodeps "${enforce[@]}" "$NEW"; then fail "the package installed without its key"; fi
    grep -q "does not verify" /tmp/last-output || fail "the package was refused for some other reason than its signature"
    if quietly "${install[@]}" "$OLDER"; then fail "dnf installed the package without its key"; fi
    grep -qiE "gpg check failed|signature verification failed" /tmp/last-output \
        || fail "dnf refused the package for some other reason than its signature"
    rpm --import "$KEY"
    quietly rpmkeys --checksig "$NEW" "$OLDER" || fail "the packages do not verify against their key"
    [ "$(grep -c 'signatures OK' /tmp/last-output)" = 2 ] || fail "a package is not signed"
    quietly rpm -i --nodeps --test "${enforce[@]}" "$NEW" || fail "the package is refused with its key imported"
    pass "refused by rpm and by dnf without the key, accepted with it"
fi

echo "=== scenario: fresh install ==="
quietly "${install[@]}" "$OLDER" || fail "dnf could not install the package"
assert_intact "fresh install"
[ "$(stat -c '%a %U:%G' "$SETTINGS")" = "640 root:johomu" ] || fail "wrong mode or owner on $SETTINGS: $(stat -c '%a %U:%G' "$SETTINGS")"
[ "$(stat -c '%a %U:%G' "$COLLECTORS")" = "644 johomu:johomu" ] || fail "wrong mode or owner on $COLLECTORS: $(stat -c '%a %U:%G' "$COLLECTORS")"
[ "$(stat -c '%a %U:%G' /var/lib/johomu)" = "700 johomu:johomu" ] || fail "wrong mode or owner on /var/lib/johomu"
[ "$(stat -c '%a %U:%G' "$CREDSTORE")" = "700 root:root" ] || fail "wrong mode or owner on $CREDSTORE"
cmp -s "$SETTINGS" /usr/share/johomu/example_settings.yaml || fail "$SETTINGS is not the shipped example"
writable="$(find /opt/johomu /usr/share/johomu ! -type l \( -perm /022 -o ! -user root \))"
[ -z "$writable" ] || fail "someone other than root can change the package's files: $writable"
systemctl is-enabled --quiet johomu && fail "installing enabled the service, which is not configured yet"
systemctl is-active --quiet johomu && fail "installing started the service, which is not configured yet"
grep -qwF "$(python_version_of "$OLDER")" <<<"$(johomu --version)" || fail "johomu --version says $(johomu --version)"
# The bundled extensions for this Python and architecture, which the MCP SDK needs all of.
quietly /opt/johomu/venv/bin/python3 -c "import mcp.server.mcpserver, pydantic_core, rpds, cryptography.hazmat.bindings._rust" \
    || fail "the MCP server's libraries do not import"
pass "installed, with the right owners, not started, and every bundled extension for this machine loads"

echo "=== scenario: configure and start ==="
set_field() { quietly johomu-set-credential --set-field "$1" "$2" || fail "could not set $1"; }
# Nothing listens here.  The collector waits and tries again, so the service stays up.
set_field influx.url http://127.0.0.1:1
set_field mcp.public_url https://mcp.example.org
set_field mcp.user tester
secret="$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
for name in influx-password mcp-password; do
    printf '%s' "$secret" | quietly johomu-set-credential "$name" || fail "could not store $name"
    [ -s "$CREDSTORE/$name.cred" ] || fail "$name was not stored in systemd-creds"
done
quietly johomu-set-credential --enable-source carbonintensity || fail "could not enable a source"
quietly systemctl enable --now johomu || fail "the service could not be enabled and started"
# Its password is only in systemd-creds, so answering shows systemd decrypted it for the service,
# and that the bundled extensions load inside the unit's sandbox.
wait_for "the MCP server answering on 127.0.0.1:8420" mcp_answers
pass "configured with systemd-creds, and the service runs"

echo "=== scenario: upgrade a running service ==="
before="$(fingerprints)"
pid="$(main_pid)"
quietly "${install[@]}" "$NEW" || fail "dnf could not upgrade the package"
[ "$(rpm -q --qf '%{VERSION}\n' johomu)" = "$(version_of "$NEW")" ] || fail "after the upgrade, installed: $(rpm -q johomu)"
assert_intact "upgrade"
[ "$(fingerprints)" = "$before" ] || fail "the upgrade changed the configuration or credentials"
left="$(find /opt/johomu/venv/lib/python3/site-packages -maxdepth 1 -name 'johomu-*.dist-info' | wc -l)"
[ "$left" = 1 ] || fail "the old version's files were left behind: $left johomu-*.dist-info"
systemctl is-active --quiet johomu || fail "the service is not running after the upgrade"
[ "$(main_pid)" != "$pid" ] || fail "the service was not restarted, so it still runs the old version"
systemctl is-enabled --quiet johomu || fail "the upgrade disabled the service"
wait_for "the MCP server answering after the upgrade" mcp_answers
grep -qwF "$(python_version_of "$NEW")" <<<"$(johomu --version)" || fail "johomu --version says $(johomu --version)"
pass "upgraded: restarted, still enabled, configuration untouched, nothing left of the old version"

echo "=== scenario: upgrade a service waiting to restart, and a stopped one ==="
quietly dnf downgrade -y "$OLDER" || fail "dnf could not go back to the older package"
wait_for "the service running the older version" mcp_answers
# Far longer than this test waits, so only the package can bring the service back.
mkdir -p /run/systemd/system/johomu.service.d
printf '[Service]\nRestartSec=600\n' >/run/systemd/system/johomu.service.d/test-restart.conf
systemctl daemon-reload
systemctl kill -s KILL johomu
is_activating() { [ "$(systemctl is-active johomu)" = activating ]; }
wait_for "the service waiting to restart" is_activating
quietly dnf upgrade -y "$NEW" || fail "dnf could not upgrade the package"
wait_for "the crashed service running again after the upgrade" mcp_answers
rm -r /run/systemd/system/johomu.service.d
systemctl daemon-reload
systemctl stop johomu
quietly dnf downgrade -y "$OLDER" || fail "dnf could not go back to the older package"
quietly dnf upgrade -y "$NEW" || fail "dnf could not upgrade the package"
[ "$(systemctl is-active johomu || true)" = inactive ] || fail "the upgrade started a service that had been stopped"
pass "a service waiting to restart comes back, and a stopped one stays stopped"

echo "=== scenario: remove ==="
quietly systemctl start johomu || fail "the service could not be started"
# Bytecode written by a hand run as root, which rpm knows nothing about.
quietly johomu --version || fail "johomu does not run"
before="$(fingerprints)"
quietly dnf remove -y johomu || fail "dnf could not remove the package"
! grep -iE 'warning|error|not empty' /tmp/last-output || fail "removing the package was not clean"
systemctl is-active --quiet johomu && fail "the service still runs after its package was removed"
[ -z "$(find /etc/systemd/system -name johomu.service)" ] || fail "the service's enablement link was left behind"
for gone in /opt/johomu /usr/share/johomu /usr/sbin/johomu /usr/sbin/johomu-set-credential /usr/lib/systemd/system/johomu.service; do
    if [ -e "$gone" ] || [ -L "$gone" ]; then fail "$gone was left behind"; fi
done
[ "$(fingerprints)" = "$before" ] || fail "removing the package changed the configuration or credentials"
pass "removed, leaving only the configuration, credentials and state"

echo "=== scenario: install again ==="
quietly "${install[@]}" "$NEW" || fail "dnf could not install the package again"
assert_intact "installing again"
[ "$(fingerprints)" = "$before" ] || fail "installing again changed the configuration or credentials left behind"
systemctl start johomu || fail "the service does not start on the configuration left behind"
wait_for "the MCP server answering after installing again" mcp_answers
quietly dnf remove -y johomu || fail "dnf could not remove the package"
pass "installed again on the configuration left behind"

echo "All passed."
