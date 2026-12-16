#!/bin/bash
# Scenario tests for the .deb's debconf/maintainer-script behaviour.
#
# Exercises the full install lifecycle against a built package: the hand-over
# from the last release under the old name, upgrade from the latest published
# release, fresh seeded install, upgrade silence,
# restart-on-upgrade, reconfigure semantics, question priority visibility,
# and purge. Everything asserted here is behaviour that regressed (or nearly
# regressed) at least once - see the commit history around PR #48.
#
# DESTRUCTIVE: installs/purges the package, creates the service user, and
# (where systemd is running) enables/starts/stops the service. Run it only on
# a disposable system - a CI runner (premerge.yaml's arm64-verify job) or a
# throwaway container, never a real install. Requires root.
#
# Usage: test-packaging.sh <path-to-built.deb>
#   The send-to-influx hand-over package build-deb.sh builds beside it is
#   found by name in the same directory.
#   HUE_TEST_SECRET       secret used for the seeded Hue credential
#                         (defaults to a random value; CI passes a masked one)
#   SKIP_RELEASE_UPGRADE  set to 1 to skip the scenarios that download a
#                         released package (e.g. no network)
set -euo pipefail

DEB="${1:?usage: test-packaging.sh <path-to-built.deb>}"
DEB="$(cd "$(dirname "$DEB")" && pwd)/$(basename "$DEB")"
SETTINGS=/etc/johomu/settings.yaml
COLLECTORS=/var/lib/johomu/collectors.yaml
CREDSTORE=/etc/johomu/credstore.encrypted
HUE_TEST_SECRET="${HUE_TEST_SECRET:-test-hue-secret-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')}"
MQTT_TEST_SECRET="${MQTT_TEST_SECRET:-test-mqtt-secret-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')}"
MCP_TEST_SECRET="${MCP_TEST_SECRET:-test-mcp-secret-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')}"
INFLUX_TEST_SECRET="${INFLUX_TEST_SECRET:-test-influx-secret-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')}"
export DEBIAN_FRONTEND=noninteractive

[ "$(id -u)" = 0 ] || { echo "must run as root (on a DISPOSABLE system)" >&2; exit 1; }

pass() { echo "PASS: $*"; }

# While SERVICE_DIAG_SINCE is set (a journalctl --since timestamp), a failure also prints the
# service's state, how often systemd restarted it, the last upgrade's output and its journal
# since that moment. A failure in a scenario that drives the running service is otherwise
# only its FAIL line, which says what was expected but not what the service did.
SERVICE_DIAG_SINCE=""
LAST_UPGRADE_OUTPUT=""
service_diagnostics() {
    [ -n "$SERVICE_DIAG_SINCE" ] || return 0
    {
        echo "--- diagnostics: service state now"
        systemctl show -p ActiveState,SubState,MainPID,NRestarts,ExecMainStatus,Result johomu 2>&1 || true
        echo "--- diagnostics: last upgrade output"
        echo "${LAST_UPGRADE_OUTPUT:-(none captured)}"
        echo "--- diagnostics: journal since $SERVICE_DIAG_SINCE"
        journalctl -u johomu --since "$SERVICE_DIAG_SINCE" --no-pager 2>&1 || true
        echo "--- end of diagnostics"
    } >&2
}
fail() { echo "FAIL: $*" >&2; service_diagnostics; exit 1; }

# $1 = what to type, then the command.  Runs it with debconf's teletype frontend, its stdin on a
# terminal fed $1.  debconf 1.5.91 (Debian 13) refuses teletype on a stdin that is not a
# terminal ("This frontend requires a controlling tty") and falls back to noninteractive, which
# shows no question at all: a piped answer is then never read, and a check that no question
# appears passes having checked nothing.  1.5.82 (Debian 12) has no such check.  script(1) runs
# the command on a pty and copies its own stdin there; an empty $1 gives the command end-of-file
# at its first prompt, as </dev/null does.  Prints the command's output without the pty's
# carriage returns, and returns its exit status.
on_teletype() {
    local input=$1
    shift
    printf '%s' "$input" \
        | DEBIAN_FRONTEND=teletype SHELL=/bin/bash script -qec "$(printf '%q ' "$@")" /dev/null 2>&1 \
        | tr -d '\r'
}

# $1 = output from on_teletype, $2 = description.  Fails if debconf fell back from teletype
# anyway, since nothing that output says about prompts could then be trusted.
assert_teletype_used() {
    if grep -q "falling back to frontend" <<<"$1"; then
        echo "$1"
        fail "$2: debconf did not use the teletype frontend"
    fi
}

HAVE_SYSTEMD=0
[ -d /run/systemd/system ] && HAVE_SYSTEMD=1

# Give systemd-creds a host key if it doesn't have one yet (containers) -
# without this, credential migration is skipped rather than tested.
systemd-creds setup >/dev/null 2>&1 || true
CREDS_WORK=0
if printf 'probe' | systemd-creds encrypt --name=probe - - >/dev/null 2>&1; then
    CREDS_WORK=1
else
    echo "note: systemd-creds encryption unavailable - credential assertions will be relaxed"
fi

# Decrypts the current credstore into a directory shaped like systemd's
# LoadCredentialEncrypted= tmpfs (one plaintext file per credential name) -
# what apply_credential_substitution() reads. A bare CLI --check-config run
# outside the service (as below) has no CREDENTIALS_DIRECTORY of its own, so
# without this a credential that lives only in systemd-creds reads back as
# unset - fine for an optional field (Hue only warns) but fatal for the
# required influx block. --name= is mandatory: on systemd 250-253 (e.g.
# Debian 12's 252) an unnamed `systemd-creds decrypt` derives the expected
# name from the input filename without stripping ".cred" and refuses the
# mismatch. A no-op (empty directory) when CREDS_WORK=0, since nothing was
# ever migrated to decrypt.
#
# A decrypt failure is NOT swallowed: this suite exists to catch exactly this
# class of regression (e.g. the systemd 250-253 ".cred"-stripping bug this
# same --name= guards against), and a field being merely optional at the
# --check-config level (Hue/MQTT/MCP) must not let a real decrypt break go
# unnoticed just because the caller only cares whether influx resolved.
# Prints the error and returns non-zero instead of calling fail() directly -
# this runs inside a $(...) subshell (see the call site), where fail()'s own
# exit would only end the subshell, not the script.
credentials_directory_for_check() {
    local dir cred name err
    dir="$(mktemp -d)"
    # Explicit, not just implied by an empty credstore: when systemd-creds
    # encryption itself is known unavailable, a *leftover* .cred file from a
    # prior run on a persistent host must not turn into a decrypt failure -
    # this run's own credential assertions are already relaxed (see the
    # CREDS_WORK note at its definition), and decrypting is meaningless when
    # nothing this run did could have produced a working credential anyway.
    [ "$CREDS_WORK" = 1 ] || { echo "$dir"; return; }
    for cred in "$CREDSTORE"/*.cred; do
        [ -e "$cred" ] || continue
        name="$(basename "$cred" .cred)"
        if ! err="$(systemd-creds decrypt "$cred" "$dir/$name" --name="$name" 2>&1)"; then
            echo "systemd-creds decrypt failed for credential '$name': $err" >&2
            rm -rf "${dir:?}"
            return 1
        fi
    done
    # Readable by the service user, as systemd makes the service's own credentials directory:
    # johomu run by hand as root does its work as that user, so a root-only copy would read as
    # no credentials at all.
    if getent passwd johomu >/dev/null 2>&1; then
        chown -R johomu: "$dir"
    fi
    echo "$dir"
}

# A local stub answering /ping like a real InfluxDB v1 server - postinst's
# --detect-influx-version makes a genuine, unauthenticated HTTP probe to route
# identity/secret to the right fields and to gate auto-enable (INFLUX_OK), and
# there is no live InfluxDB anywhere in this environment. Without this, InfluxDB
# never counts as configured on a first-ever install, so hue/nuki below would
# never actually land in sources: via auto-enable - the scenarios would still
# pass (nothing here asserts sources: content), but the auto-enable path itself,
# and everything downstream that depends on something actually being configured
# (e.g. the service staying active), would silently go untested.
FAKE_INFLUX_PORT=18086
python3 - "$FAKE_INFLUX_PORT" >/tmp/fake-influx.log 2>&1 <<'PYEOF' &
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/ping":
            self.send_response(204)
            self.send_header("X-Influxdb-Version", "1.8.10")
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args):
        pass


HTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
PYEOF
FAKE_INFLUX_PID=$!
# Scratch files the scenarios make go here, and only this directory is removed on the way out.
WORK=$(mktemp -d)
trap 'kill "$FAKE_INFLUX_PID" 2>/dev/null || true; rm -rf "${WORK:?}"' EXIT

# grep -q exits 1 for "no match" (the outcome asserted here) but 2 for a real
# error (unreadable path) - a bare `! grep` would silently pass on an error
# without having checked anything. Assert the exact exit code instead.
assert_secret_absent() {
    local secret
    for secret in "$HUE_TEST_SECRET" "$MQTT_TEST_SECRET" "$INFLUX_TEST_SECRET"; do
        set +e
        # -F --: the secret is a literal string, not a regex - a CI-provided
        # value containing metacharacters (or starting with a dash) must not
        # change what this asserts.
        grep -rqF -- "$secret" "$1"
        local status=$?
        set -e
        [ "$status" -eq 1 ] || fail "expected no match (exit 1) for a secret in $1, got exit $status"
    done
}

# Hue-only seeding - used against a *released* package, whose templates may
# predate the nuki choice and the mqtt-* questions: preseeding answers for
# templates the old package doesn't ship (or a multiselect value outside its
# Choices) is undefined-behaviour territory, so the release scenarios stick to
# what such a package understands.
#
# influx-identity/influx-secret point at the local stub HTTP server
# (FAKE_INFLUX_PORT), not left blank: postinst only ever adds a source to
# sources: when InfluxDB counts as configured, which needs a resolved
# identity+secret pair or an already-stored InfluxDB credential.  Without one,
# hue is never auto-enabled, sources: stays empty, and --check-config fails
# with "no sources are configured", which the release scenarios assert does
# not happen.
seed_answers() {
    debconf-set-selections <<EOF
johomu johomu/sources-to-configure multiselect hue
johomu johomu/influx-url string http://127.0.0.1:${FAKE_INFLUX_PORT}
johomu johomu/influx-identity string ci-influx-user
johomu johomu/influx-secret password ${INFLUX_TEST_SECRET}
johomu johomu/hue-host string ci-test-bridge.example.com
johomu johomu/hue-user password ${HUE_TEST_SECRET}
johomu johomu/hue-temperature-units select C
EOF
}

# The same answers under the old name's debconf namespace, for the last
# release under that name.
seed_answers_old_name() {
    debconf-set-selections <<EOF
send-to-influx send-to-influx/sources-to-configure multiselect hue
send-to-influx send-to-influx/influx-url string http://127.0.0.1:${FAKE_INFLUX_PORT}
send-to-influx send-to-influx/influx-identity string ci-influx-user
send-to-influx send-to-influx/influx-secret password ${INFLUX_TEST_SECRET}
send-to-influx send-to-influx/hue-host string ci-test-bridge.example.com
send-to-influx send-to-influx/hue-user password ${HUE_TEST_SECRET}
send-to-influx send-to-influx/hue-temperature-units select C
EOF
}

# Full seeding for the package under test: hue plus nuki, exercising the
# conditional shared-MQTT-block flow (broker fields applied, password migrated
# to systemd-creds) alongside the established hue path.
seed_answers_nuki() {
    seed_answers
    debconf-set-selections <<EOF
johomu johomu/sources-to-configure multiselect hue, nuki
johomu johomu/mqtt-broker-host string ci-mqtt-broker.example.com
johomu johomu/mqtt-username string ci-mqtt-reader
johomu johomu/mqtt-password password ${MQTT_TEST_SECRET}
johomu johomu/mcp-enable boolean true
johomu johomu/mcp-public-url string https://ci-mcp.example.org
johomu johomu/mcp-user string ci-mcp-user
johomu johomu/mcp-password password ${MCP_TEST_SECRET}
EOF
}

# $1 = description. Interactive-frontend install with no input available: any
# debconf prompt or dpkg conffile prompt would show up in the output (and get
# EOF), which is exactly what these upgrades must never produce.
upgrade_and_assert_silent() {
    local out
    LAST_UPGRADE_OUTPUT=""
    out=$(on_teletype "" dpkg -i "$DEB") || { echo "$out"; fail "$1: dpkg -i failed"; }
    assert_teletype_used "$out" "$1"
    grep -qi "InfluxDB URL\|Hue bridge\|data sources do you want" <<<"$out" && { echo "$out"; fail "$1: prompted debconf questions"; }
    grep -q "(Y/I/N/O/D/Z)" <<<"$out" && { echo "$out"; fail "$1: conffile prompt appeared"; }
    grep -qi "not fully configured\|not provided - skipping" <<<"$out" && { echo "$out"; fail "$1: emitted configuration warnings"; }
    grep -q "johomu upgraded" <<<"$out" || { echo "$out"; fail "$1: upgrade message missing"; }
    LAST_UPGRADE_OUTPUT="$out"
}

# --- Scenarios: hand-over from the last release under the old name -----------
# The project was packaged as send-to-influx up to 7.2.  These install that release, seed it
# with a configuration, state and credentials, and then install the pair this build makes: the
# empty send-to-influx that depends on johomu, and johomu.  johomu must carry everything across
# without a question, copying rather than moving; going back to 7.2 must find the old install
# exactly as it was; and purging the old name must remove what it left without touching johomu.
# Pinned rather than "latest": the last release under the old name never changes.
OLD_NAME_RELEASE=7.2
OLD_NAME_DEB_FILE="$(dirname "$DEB")/send-to-influx_$(dpkg-deb -f "$DEB" Version)_all.deb"
OLD_SETTINGS=/etc/send-to-influx/settings.yaml
OLD_CREDSTORE=/etc/send-to-influx/credstore.encrypted
OLD_STATE=/var/lib/send-to-influx

# $1 = the package name.  Fails listing anything the package or its maintainer scripts made
# that is still there.  Checked rather than deleted: a purge that leaves something behind is a
# fault, and removing the leftovers here would hide it.
assert_nothing_left() {
    local name=$1 left="" p
    for p in "/etc/$name" "/var/lib/$name" "/etc/systemd/system/$name.service.d" "/opt/$name" \
        "/etc/rsyslog.d/49-$name.conf" "/etc/logrotate.d/$name" "/usr/lib/systemd/system/$name.service" \
        "/usr/sbin/$name-set-credential" "/usr/share/$name" \
        "/etc/systemd/system/multi-user.target.wants/$name.service"; do
        if [ -e "$p" ] || [ -L "$p" ]; then left="$left $p"; fi
    done
    for p in /var/log/"$name".log* /run/johomu.old-service-was-*; do
        if [ -e "$p" ]; then left="$left $p"; fi
    done
    getent passwd "$name" >/dev/null 2>&1 && left="$left user:$name"
    getent group "$name" >/dev/null 2>&1 && left="$left group:$name"
    grep -q . < <(debconf-show "$name" 2>/dev/null) && left="$left debconf:$name"
    [ -z "$left" ] || fail "purging $name left behind:$left"
    return 0
}

# Purges whichever of the two packages are installed, through dpkg alone, and checks nothing
# under either name is left, so each hand-over starts from nothing and every purge is checked.
purge_both() {
    local installed=() name
    for name in johomu send-to-influx; do
        if grep -q "ok \(installed\|config-files\|half\|unpacked\)" < <(dpkg-query -W -f='${Status}' "$name" 2>/dev/null); then
            installed+=("$name")
        fi
    done
    if [ "${#installed[@]}" -gt 0 ]; then
        dpkg -P "${installed[@]}" >/dev/null 2>&1 || dpkg -P "${installed[@]}"
    fi
    assert_nothing_left johomu
    assert_nothing_left send-to-influx
}

# $1 = the old service's state before the hand-over: running-enabled (the default),
# stopped-enabled, running-disabled or failed-enabled.  Installs 7.2 with a configuration, a
# credential where systemd-creds works, and something in its state directory, then puts the
# service in that state where systemd runs.  Sets EXPECT_ACTIVE and EXPECT_ENABLED to what
# johomu must do afterwards, and records what the old install looked like.
install_old_release() {
    local state=${1:-running-enabled}
    purge_both
    seed_answers_old_name
    dpkg -i "$OLD_RELEASE_DEB" >/dev/null 2>&1 || dpkg -i "$OLD_RELEASE_DEB"
    sed -i 's/ci-test-bridge.example.com/hand-edited.example.com/' "$OLD_SETTINGS"
    grep -q "hand-edited.example.com" "$OLD_SETTINGS" || fail "test setup: the old settings have no hue host to edit"
    # Something in the state directory, as the spool or the controls would leave there.
    # systemd makes the directory from StateDirectory= when the service first starts, so
    # without systemd, or before a start, it is made here the way systemd would.
    install -d -o send-to-influx -g send-to-influx -m 700 "$OLD_STATE"
    runuser -u send-to-influx -- sh -c "echo ci-state > $OLD_STATE/ci-state-marker"
    EXPECT_ACTIVE=0
    EXPECT_ENABLED=0
    if [ "$HAVE_SYSTEMD" = 1 ]; then
        case "$state" in
            running-enabled)
                systemctl enable --now send-to-influx >/dev/null 2>&1 || true
                EXPECT_ENABLED=1
                ;;
            stopped-enabled)
                systemctl enable send-to-influx >/dev/null 2>&1
                EXPECT_ENABLED=1
                ;;
            running-disabled)
                systemctl start send-to-influx >/dev/null 2>&1 || true
                ;;
            failed-enabled)
                # Failed as a configuration error leaves it: exit 1, which the unit does not
                # restart.  A runtime drop-in, under /run where systemd forgets it at the next boot
                # anyway, makes the start fail without touching the old install's files, and stops
                # the 5-second restart that would otherwise start it again once the drop-in is
                # gone; it is removed before the hand-over, leaving the unit failed.
                systemctl enable send-to-influx >/dev/null 2>&1
                mkdir -p /run/systemd/system/send-to-influx.service.d
                printf '[Service]\nExecStartPre=/bin/false\nRestart=no\n' > /run/systemd/system/send-to-influx.service.d/ci-fail.conf
                systemctl daemon-reload
                systemctl start send-to-influx >/dev/null 2>&1 && fail "test setup: send-to-influx started despite ExecStartPre=/bin/false"
                rm -f /run/systemd/system/send-to-influx.service.d/ci-fail.conf
                rmdir /run/systemd/system/send-to-influx.service.d
                systemctl daemon-reload
                systemctl is-failed --quiet send-to-influx || fail "test setup: send-to-influx is not in the failed state"
                EXPECT_ENABLED=1
                ;;
            *) fail "test setup: unknown old service state $state" ;;
        esac
        sleep 3
        if systemctl is-active --quiet send-to-influx; then
            EXPECT_ACTIVE=1
        elif [ "${state%%-*}" = running ]; then
            echo "note: send-to-influx $OLD_NAME_RELEASE did not stay running; the hand-over is checked without a running service"
        fi
    fi
    old_settings_sum=$(md5sum < "$OLD_SETTINGS")
    old_creds_listing=$(cd "$OLD_CREDSTORE" 2>/dev/null && ls -1 *.cred 2>/dev/null | sort || true)
}

# $1 = description, then the dpkg command line.  Runs it through teletype with no input, so any
# question would show, and checks the output says nothing a hand-over must not.  Leaves the
# output in HAND_OVER_OUT.
hand_over() {
    local label=$1
    shift
    HAND_OVER_OUT=$(on_teletype "" "$@") || { echo "$HAND_OVER_OUT"; fail "$label: $* failed"; }
    assert_teletype_used "$HAND_OVER_OUT" "$label"
    LAST_UPGRADE_OUTPUT="$HAND_OVER_OUT"
    grep -qi "InfluxDB URL\|Hue bridge\|data sources do you want" <<<"$HAND_OVER_OUT" \
        && { echo "$HAND_OVER_OUT"; fail "$label: prompted debconf questions"; }
    grep -q "(Y/I/N/O/D/Z)" <<<"$HAND_OVER_OUT" && { echo "$HAND_OVER_OUT"; fail "$label: conffile prompt appeared"; }
    # The old venv holds files dpkg never installed (the per-minor links, __pycache__), so
    # unless it is gone before the unpack dpkg warns about every directory it cannot remove.
    grep -q "unable to delete old directory" <<<"$HAND_OVER_OUT" \
        && { grep "unable to delete" <<<"$HAND_OVER_OUT"; fail "$label: dpkg could not remove the old release's directories"; }
    return 0
}

# $1 = description.  Everything the old install had is where johomu looks for it, split, owned
# and decrypting, the originals are untouched, and johomu took over the old service's state.
assert_handed_over() {
    local label=$1
    grep -q "send-to-influx is now johomu" <<<"$HAND_OVER_OUT" \
        || { echo "$HAND_OVER_OUT"; fail "$label: the message saying where everything now lives is missing"; }
    grep -q "could not split" <<<"$HAND_OVER_OUT" && { echo "$HAND_OVER_OUT"; fail "$label: the old settings could not be split"; }
    grep -q '^state=done$' /etc/johomu/.hand-over 2>/dev/null || fail "$label: the hand-over record does not say done"

    # Copied, never moved: the old install is exactly as it was.
    [ "$(md5sum < "$OLD_SETTINGS")" = "$old_settings_sum" ] || fail "$label: the old settings.yaml was modified"
    [ -f "$OLD_STATE/ci-state-marker" ] || fail "$label: the old state was moved rather than copied"
    [ "$(cd "$OLD_CREDSTORE" 2>/dev/null && ls -1 *.cred 2>/dev/null | sort || true)" = "$old_creds_listing" ] \
        || fail "$label: the old credential store changed"

    # Everything is now where johomu looks for it, split and owned correctly.
    [ -f "$SETTINGS" ] || fail "$label: $SETTINGS was not created"
    [ -f "$COLLECTORS" ] || fail "$label: $COLLECTORS was not created"
    # The service reads its fixed settings and cannot change them, whatever the old file was.
    [ "$(stat -c '%U:%G %a' "$SETTINGS")" = "root:johomu 640" ] || fail "$label: settings.yaml is $(stat -c '%U:%G %a' "$SETTINGS"), not root:johomu 640"
    [ "$(stat -c '%U:%G' "$COLLECTORS")" = "johomu:johomu" ] || fail "$label: collectors.yaml owner is $(stat -c '%U:%G' "$COLLECTORS")"
    [ "$(cat /var/lib/johomu/ci-state-marker 2>/dev/null)" = ci-state ] || fail "$label: the state directory was not copied"
    [ "$(stat -c '%U' /var/lib/johomu/ci-state-marker)" = johomu ] || fail "$label: the copied state is not owned by the johomu user"
    /opt/johomu/venv/bin/python3 - "$SETTINGS" "$COLLECTORS" <<'PYEOF' || fail "$label: the settings were not split as expected"
import sys
import yaml
fixed = yaml.safe_load(open(sys.argv[1], encoding="utf8"))
collector = yaml.safe_load(open(sys.argv[2], encoding="utf8"))
assert fixed["hue"]["host"] == "hand-edited.example.com", fixed["hue"]
assert "sources" not in fixed, "sources left in the fixed settings"
assert "interval" not in fixed["hue"], "a collector setting left in the fixed settings"
assert "hue" in (collector.get("sources") or []), collector.get("sources")
assert "interval" in collector["hue"], collector["hue"]
assert "host" not in collector["hue"], "a fixed setting moved to the collector settings"
PYEOF
    if [ -n "$old_creds_listing" ]; then
        [ "$(cd "$CREDSTORE" && ls -1 *.cred | sort)" = "$old_creds_listing" ] \
            || fail "$label: not every credential was copied"
        grep -q "$CREDSTORE/" /etc/systemd/system/johomu.service.d/50-credentials.conf \
            || fail "$label: the copied credentials drop-in does not point at $CREDSTORE"
        grep -q "/etc/send-to-influx" /etc/systemd/system/johomu.service.d/50-credentials.conf \
            && fail "$label: the copied credentials drop-in still points into /etc/send-to-influx"
    fi
    # The credentials decrypt under the new install and the configuration is valid there.
    local creds_dir check_status=0 check_out
    creds_dir="$(credentials_directory_for_check)" || fail "$label: could not decrypt the copied credentials"
    check_out=$(CREDENTIALS_DIRECTORY="$creds_dir" STATE_DIRECTORY=/var/lib/johomu \
        /opt/johomu/venv/bin/johomu --settings "$SETTINGS" --check-config 2>&1) || check_status=$?
    rm -rf "${creds_dir:?}"
    [ "$check_status" -eq 0 ] || fail "$label: the copied configuration does not pass --check-config: $check_out"
    assert_secret_absent "$SETTINGS"
    assert_secret_absent "$COLLECTORS"

    if [ "$HAVE_SYSTEMD" = 1 ]; then
        systemctl is-active --quiet send-to-influx && fail "$label: the old service is still running"
        [ -L /etc/systemd/system/multi-user.target.wants/send-to-influx.service ] \
            && fail "$label: the old service is still enabled"
        if [ "$EXPECT_ENABLED" = 1 ]; then
            systemctl is-enabled --quiet johomu || fail "$label: johomu was not enabled, though the old service was"
        else
            systemctl is-enabled --quiet johomu && fail "$label: johomu was enabled, though the old service was not"
        fi
        if [ "$EXPECT_ACTIVE" = 1 ]; then
            systemctl is-active --quiet johomu || fail "$label: johomu was not started, though the old service was running"
        else
            systemctl is-active --quiet johomu && fail "$label: johomu was started, though the old service was not running"
        fi
    fi
    return 0
}

OLD_RELEASE_DEB=""
if [ "${SKIP_RELEASE_UPGRADE:-0}" = 1 ]; then
    echo "note: skipping the hand-over scenarios (SKIP_RELEASE_UPGRADE=1)"
elif [ ! -f "$OLD_NAME_DEB_FILE" ]; then
    fail "the hand-over package $OLD_NAME_DEB_FILE was not built beside $DEB"
else
    auth=()
    [ -n "${GITHUB_TOKEN:-}" ] && auth=(-H "Authorization: Bearer $GITHUB_TOKEN")
    old_url=$(curl -fsSL "${auth[@]}" "https://api.github.com/repos/L337-org/johomu/releases/tags/$OLD_NAME_RELEASE" 2>/dev/null \
        | grep -o 'https://[^"]*/send-to-influx_[^"]*_all\.deb' | head -1) || true
    # No auth on the asset download: the token is only needed for API rate
    # limits, and the download redirects cross-host (older curl would forward
    # the Authorization header there, which the object store rejects).
    if [ -n "$old_url" ] && curl -fsSL -o "$WORK/old-name-release.deb" "$old_url"; then
        OLD_RELEASE_DEB="$WORK/old-name-release.deb"
    else
        echo "note: skipping the hand-over scenarios (could not download send-to-influx $OLD_NAME_RELEASE)"
    fi
fi

if [ -n "$OLD_RELEASE_DEB" ]; then
    echo "=== scenario: hand-over from send-to-influx $(dpkg-deb -f "$OLD_RELEASE_DEB" Version) ==="
    install_old_release running-enabled
    # Both packages in one run, in the order apt unpacks them (read from an apt upgrade's
    # term.log): johomu first, then the hand-over package, whose preinst stops the old
    # service; both are unpacked before either is configured, so that still happens before
    # johomu's postinst runs.
    hand_over "hand-over" dpkg -i "$DEB" "$OLD_NAME_DEB_FILE"
    assert_handed_over "hand-over"
    # The old answers are carried across, so a later dpkg-reconfigure offers them as 7.2 would
    # have, seen flags included; the secrets, cleared after use under the old name, are not.
    answers=$(debconf-show johomu 2>/dev/null)
    for expected in "* johomu/influx-url: http://127.0.0.1:${FAKE_INFLUX_PORT}" \
        "* johomu/sources-to-configure: hue" "* johomu/hue-host: ci-test-bridge.example.com" \
        "* johomu/hue-temperature-units: C"; do
        grep -qxF "$expected" <<<"$answers" || { echo "$answers"; fail "hand-over did not carry the answer '$expected' across"; }
    done
    grep -q "$HUE_TEST_SECRET" <<<"$answers" && fail "hand-over carried a secret into johomu's debconf answers"
    # The venv's per-minor links are made by postinst, not shipped: the floor, read from the
    # package's own Depends: so raising it needs no edit here, a minor in between, and the ceiling.
    floor=$(dpkg-deb -f "$DEB" Depends | sed -n 's/.*python3 (>= 3\.\([0-9]*\)).*/\1/p')
    [ -n "$floor" ] || fail "could not read the python3 floor from the package's Depends:"
    for m in "$floor" $((floor + 1)) 30; do
        [ "$(readlink "/opt/johomu/venv/lib/python3.$m")" = python3 ] \
            || fail "venv lib/python3.$m is not a symlink to python3"
    done
    # The old release's code is gone: dpkg removed what it shipped, the hand-over package
    # what the old postinst made.
    [ ! -e /opt/send-to-influx ] || fail "/opt/send-to-influx survived the hand-over: $(ls -R /opt/send-to-influx | head -5)"
    pass "hand-over: silent, everything copied and split, originals untouched, service state carried across"

    # Going back: stop johomu and reinstall the old release, which must find its own files.
    if [ "$HAVE_SYSTEMD" = 1 ]; then
        systemctl disable --now johomu >/dev/null 2>&1 || true
    fi
    dpkg -i "$OLD_RELEASE_DEB" >/dev/null 2>&1 || dpkg -i "$OLD_RELEASE_DEB"
    [ "$(dpkg-query -W -f='${Version}' send-to-influx)" = "$(dpkg-deb -f "$OLD_RELEASE_DEB" Version)" ] \
        || fail "going back did not reinstall send-to-influx $OLD_NAME_RELEASE"
    [ "$(md5sum < "$OLD_SETTINGS")" = "$old_settings_sum" ] || fail "going back changed the old settings.yaml"
    creds_dir="$(CREDSTORE="$OLD_CREDSTORE" credentials_directory_for_check)" \
        || fail "could not decrypt the old credentials after going back"
    check_status=0
    check_out=$(CREDENTIALS_DIRECTORY="$creds_dir" STATE_DIRECTORY="$OLD_STATE" \
        /opt/send-to-influx/venv/bin/send-to-influx --settings "$OLD_SETTINGS" --check-config 2>&1) || check_status=$?
    rm -rf "${creds_dir:?}"
    [ "$check_status" -eq 0 ] || fail "send-to-influx $OLD_NAME_RELEASE does not accept its configuration after going back: $check_out"
    pass "going back: send-to-influx $OLD_NAME_RELEASE reinstalls over the hand-over and finds its configuration"

    # Forward again: johomu already has a configuration, so nothing is copied a second time.
    johomu_settings_sum=$(md5sum < "$SETTINGS")
    dpkg -i "$OLD_NAME_DEB_FILE" >/dev/null 2>&1 || dpkg -i "$OLD_NAME_DEB_FILE"
    [ "$(md5sum < "$SETTINGS")" = "$johomu_settings_sum" ] || fail "handing over again rewrote johomu's settings.yaml"
    if [ "$HAVE_SYSTEMD" = 1 ]; then
        systemctl is-active --quiet send-to-influx && fail "the old service is running after handing over again"
    fi
    [ ! -e /run/johomu.old-service-was-active ] && [ ! -e /run/johomu.old-service-was-enabled ] \
        || fail "the hand-over package left markers behind when johomu was already configured"
    pass "handing over again: johomu's configuration is left alone"

    # Purging the old name removes everything it left, and johomu keeps working.
    dpkg -P send-to-influx >/dev/null 2>&1 || dpkg -P send-to-influx
    assert_nothing_left send-to-influx
    grep -q "install ok installed" < <(dpkg-query -W -f='${Status}' johomu 2>/dev/null) \
        || fail "purging send-to-influx removed johomu"
    [ -f "$SETTINGS" ] && [ -f "$COLLECTORS" ] && [ -f /var/lib/johomu/ci-state-marker ] \
        || fail "purging send-to-influx removed johomu's copies"
    creds_dir="$(credentials_directory_for_check)" || fail "could not decrypt johomu's credentials after purging send-to-influx"
    check_status=0
    CREDENTIALS_DIRECTORY="$creds_dir" STATE_DIRECTORY=/var/lib/johomu \
        /opt/johomu/venv/bin/johomu --settings "$SETTINGS" --check-config >/dev/null 2>&1 || check_status=$?
    rm -rf "${creds_dir:?}"
    [ "$check_status" -eq 0 ] || fail "johomu's configuration is no longer valid after purging send-to-influx"
    pass "purging send-to-influx: everything under the old name removed, johomu untouched"

    dpkg -P johomu >/dev/null 2>&1 || dpkg -P johomu
    assert_nothing_left johomu
    pass "handed-over install purged cleanly"

    # --- A hand-over that fails part-way is finished by the retry ------------------
    # Each step of the copy is made to fail once, through a shim earlier on PATH that fails one
    # call matching that step and then gets out of the way.  dpkg leaves johomu half
    # configured; `dpkg --configure -a`, what apt -f install runs, must then finish the copy
    # completely, still without a question.  The last case fails after the copy is finished, in
    # the rest of postinst, where the retry must know the install was handed over and so apply
    # no debconf answers to it.
    echo "=== scenario: a hand-over that fails part-way is finished by the retry ==="
    SHIM="$WORK/fail-shim"
    mkdir -p "$SHIM"
    for step in "cp|-a /var/lib/send-to-influx/." "install|/etc/johomu/settings.yaml" \
        "runuser|collectors.yaml" "cp|credstore.encrypted" "sed|credstore.encrypted" \
        "chown|-h johomu:johomu /var/lib/johomu|1"; do
        # command|arguments to match|how many matching calls to let through first.  The last
        # case lets the copy's own chown through and fails the one after the copy is finished.
        command_name=${step%%|*}
        pattern=${step#*|}
        skip=0
        case "$pattern" in *"|"*) skip=${pattern#*|}; pattern=${pattern%|*} ;; esac
        real=$(command -v "$command_name")
        # Fails one call whose arguments contain the pattern (for chown, are exactly it, since
        # the copy also calls chown with it inside a longer argument list), after letting the
        # number of matching calls in the armed file through, then runs the real command.
        cat > "$SHIM/$command_name" <<SHIMEOF
#!/bin/bash
args="\$*"
matches=0
if [ "$command_name" = chown ]; then
    [ "\$args" = "$pattern" ] && matches=1
else
    [ "\$args" != "\${args#*"$pattern"}" ] && matches=1
fi
if [ -e "$SHIM/armed" ] && [ "\$matches" = 1 ]; then
    left=\$(cat "$SHIM/armed")
    if [ "\$left" -gt 0 ]; then
        echo \$((left - 1)) > "$SHIM/armed"
        exec "$real" "\$@"
    fi
    rm -f "$SHIM/armed"
    echo "ci-fail-shim: failing $command_name \$args" >&2
    exit 1
fi
exec "$real" "\$@"
SHIMEOF
        chmod 755 "$SHIM/$command_name"
        install_old_release running-enabled
        echo "$skip" > "$SHIM/armed"
        set +e
        failed_out=$(PATH="$SHIM:$PATH" dpkg -i "$DEB" "$OLD_NAME_DEB_FILE" 2>&1)
        failed_status=$?
        set -e
        rm -f "$SHIM/$command_name"
        [ -e "$SHIM/armed" ] && { echo "$failed_out"; fail "test setup: the $command_name step matching '$pattern' was never reached"; }
        [ "$failed_status" -ne 0 ] || { echo "$failed_out"; fail "test setup: the hand-over succeeded although $command_name failed"; }
        grep -q "ci-fail-shim: failing $command_name" <<<"$failed_out" \
            || { echo "$failed_out"; fail "test setup: the shim did not report failing $command_name"; }
        if [ "$skip" -gt 0 ]; then
            grep -q '^state=done$' /etc/johomu/.hand-over || fail "test setup: the copy had not finished when $command_name failed"
            copied_sums=$(md5sum "$SETTINGS" "$COLLECTORS")
        fi
        hand_over "retry after $command_name failed" dpkg --configure -a
        assert_handed_over "retry after $command_name failed"
        if [ "$skip" -gt 0 ]; then
            # Failed after the copy finished: the retry must still treat it as a hand-over, and
            # so leave the copied settings exactly as the copy wrote them.
            [ "$(md5sum "$SETTINGS" "$COLLECTORS")" = "$copied_sums" ] \
                || fail "the retry after the copy finished changed the copied settings"
        fi
        pass "a hand-over that failed at '$command_name $pattern' is finished by dpkg --configure -a"
    done
    purge_both

    # --- The old service's state is carried across, whatever it was ----------------
    if [ "$HAVE_SYSTEMD" = 1 ]; then
        echo "=== scenario: the old service's state is carried across ==="
        for state in stopped-enabled running-disabled failed-enabled; do
            install_old_release "$state"
            hand_over "hand-over from $state" dpkg -i "$DEB" "$OLD_NAME_DEB_FILE"
            assert_handed_over "hand-over from $state"
            pass "hand-over from a $state service: johomu enabled=$EXPECT_ENABLED, running=$EXPECT_ACTIVE, as the old one was"
        done
        purge_both
    else
        echo "note: skipping the old-service-state scenarios (systemd not running here)"
    fi

    # --- johomu installed on its own over 7.2 --------------------------------------
    # Someone installs johomu directly, with 7.2 still installed and no hand-over package.  The
    # copy happens all the same, and johomu's postinst stops and disables the old service, so
    # the two never run at once.  The hand-over package arriving later changes nothing.
    echo "=== scenario: johomu installed on its own over 7.2 ==="
    install_old_release running-enabled
    hand_over "johomu alone" dpkg -i "$DEB"
    assert_handed_over "johomu alone"
    [ "$(dpkg-query -W -f='${Version}' send-to-influx)" = "$(dpkg-deb -f "$OLD_RELEASE_DEB" Version)" ] \
        || fail "installing johomu alone changed the installed send-to-influx"
    johomu_settings_sum=$(md5sum < "$SETTINGS")
    hand_over "hand-over package after johomu" dpkg -i "$OLD_NAME_DEB_FILE"
    [ "$(md5sum < "$SETTINGS")" = "$johomu_settings_sum" ] || fail "the hand-over package arriving later rewrote johomu's settings.yaml"
    if [ "$HAVE_SYSTEMD" = 1 ]; then
        systemctl is-active --quiet send-to-influx && fail "the old service runs after the hand-over package arrived"
        if [ "$EXPECT_ACTIVE" = 1 ]; then
            systemctl is-active --quiet johomu || fail "johomu stopped when the hand-over package arrived"
        fi
    fi
    pass "johomu installed alone over 7.2 carries everything across; the hand-over package later changes nothing"
    purge_both

    # --- An old settings file the split cannot read ---------------------------------
    # The examples are installed instead, the message says how to split it by hand, and the
    # original is left exactly as it was.
    echo "=== scenario: an old settings file the split cannot read ==="
    install_old_release stopped-enabled
    printf 'hue: [unclosed\n' >> "$OLD_SETTINGS"
    old_settings_sum=$(md5sum < "$OLD_SETTINGS")
    hand_over "unreadable old settings" dpkg -i "$DEB" "$OLD_NAME_DEB_FILE"
    grep -q "could not split $OLD_SETTINGS" <<<"$HAND_OVER_OUT" \
        || { echo "$HAND_OVER_OUT"; fail "an unreadable old settings file was not reported"; }
    grep -q "Settings files" <<<"$HAND_OVER_OUT" || { echo "$HAND_OVER_OUT"; fail "the report does not say how to split the file by hand"; }
    [ "$(md5sum < "$OLD_SETTINGS")" = "$old_settings_sum" ] || fail "the unreadable old settings.yaml was modified"
    cmp -s /usr/share/johomu/example_settings.yaml "$SETTINGS" || fail "the example settings were not installed in place of the unreadable file"
    [ -f "$COLLECTORS" ] || fail "the example collector settings were not installed"
    [ "$(cat /var/lib/johomu/ci-state-marker 2>/dev/null)" = ci-state ] || fail "the state was not copied when the settings could not be split"
    pass "an unreadable old settings file: reported, examples installed, the original untouched"
    purge_both

    # --- Every setting and every credential 7.2 knows moves across intact ----------
    # 7.2's full shipped example, with a different random value stored through 7.2's own
    # credential command for every credential it knows.  Merging the two new files must give
    # back the old settings, apart from paths that pointed into an old directory, and every
    # credential must decrypt under its own name to the value stored.  The values are made up:
    # what is checked is that they move, not that they work, so nothing here needs a real
    # device or account.
    if [ "$CREDS_WORK" = 1 ]; then
        echo "=== scenario: every setting and credential 7.2 knows moves across intact ==="
        install_old_release stopped-enabled
        cp /usr/share/send-to-influx/example_settings.yaml "$OLD_SETTINGS"
        # A second bridge, as the example's comment describes adding one.
        sed -i -e 's/^  # host2: /  host2: /' -e 's/^  # user2: /  user2: /' "$OLD_SETTINGS"
        grep -q '^  user2: ' "$OLD_SETTINGS" || fail "test setup: could not add a second bridge to 7.2's example"
        VALUES="$WORK/credential-values"
        mkdir -p "$VALUES"
        chmod 700 "$VALUES"
        # hue-user2 too: 7.2 stored a second bridge's key but never listed it in the drop-in.
        for name in influx-token influx-user influx-password hue-user hue-user2 mqtt-password mcp-password myenergi-apikey octopus-api-key; do
            od -An -N12 -tx1 /dev/urandom | tr -d ' \n' > "$VALUES/$name"
            /usr/sbin/send-to-influx-set-credential "$name" < "$VALUES/$name" >/dev/null \
                || fail "test setup: send-to-influx $OLD_NAME_RELEASE could not store $name"
        done
        cp "$OLD_SETTINGS" "$WORK/old-settings.yaml"
        old_settings_sum=$(md5sum < "$OLD_SETTINGS")
        old_creds_listing=$(cd "$OLD_CREDSTORE" && ls -1 *.cred | sort)
        hand_over "full settings" dpkg -i "$DEB" "$OLD_NAME_DEB_FILE"
        grep -q "could not split" <<<"$HAND_OVER_OUT" && { echo "$HAND_OVER_OUT"; fail "the full example could not be split"; }
        [ "$(md5sum < "$OLD_SETTINGS")" = "$old_settings_sum" ] || fail "the full old settings.yaml was modified"
        [ "$(cd "$CREDSTORE" && ls -1 *.cred | sort)" = "$old_creds_listing" ] || fail "not every credential was copied"
        for cred in $old_creds_listing; do
            name=${cred%.cred}
            grep -qx "LoadCredentialEncrypted=$name:$CREDSTORE/$name.cred" /etc/systemd/system/johomu.service.d/50-credentials.conf \
                || fail "the copied drop-in does not load $name from $CREDSTORE"
            value=$(systemd-creds decrypt --name="$name" "$CREDSTORE/$name.cred" -) \
                || fail "the copied $name credential does not decrypt under its own name"
            [ "$value" = "$(cat "$VALUES/$name")" ] || fail "the copied $name credential decrypts to a different value"
        done
        /opt/johomu/venv/bin/python3 - "$WORK/old-settings.yaml" "$SETTINGS" "$COLLECTORS" <<'PYEOF' \
            || fail "the split settings do not merge back to the old settings"
import sys
import yaml
from johomu.credentials import SENTINEL_PREFIX
from johomu.settings_split import merge

RENAMED = (("/etc/send-to-influx/", "/etc/johomu/"), ("/var/lib/send-to-influx/", "/var/lib/johomu/"),
           ("/var/log/send-to-influx", "/var/log/johomu"))


def normalise(value, rename):
    if isinstance(value, dict):
        return {k: normalise(v, rename) for k, v in value.items()}
    if isinstance(value, list):
        return [normalise(v, rename) for v in value]
    if isinstance(value, str):
        if value.startswith(SENTINEL_PREFIX):
            return "<stored credential>"
        if rename:
            for old, new in RENAMED:
                if value.startswith(old):
                    return new + value[len(old):]
    return value


old = normalise(yaml.safe_load(open(sys.argv[1], encoding="utf8")), rename=True)
fixed = yaml.safe_load(open(sys.argv[2], encoding="utf8"))
collector = yaml.safe_load(open(sys.argv[3], encoding="utf8"))
new = normalise(merge(fixed, collector), rename=False)
if old != new:
    for key in sorted(set(old) | set(new)):
        if old.get(key) != new.get(key):
            print(f"  {key}: old {old.get(key)!r}\n  {' ' * len(key)}  new {new.get(key)!r}")
    sys.exit(1)
PYEOF
        pass "every setting in 7.2's example and every credential it knows moved across intact"
        purge_both
    else
        echo "note: skipping the full-settings hand-over (systemd-creds encryption unavailable)"
    fi
fi

# --- Scenario: upgrade over the latest published johomu release ---------------
# Proves new-over-released rather than only new-over-new.  Skipped when the latest release has no
# johomu package to download; the hand-over scenarios above cover the upgrade from send-to-influx.
if [ "${SKIP_RELEASE_UPGRADE:-0}" != 1 ]; then
    RELEASED_DEB=""
    auth=()
    [ -n "${GITHUB_TOKEN:-}" ] && auth=(-H "Authorization: Bearer $GITHUB_TOKEN")
    released_url=$(curl -fsSL "${auth[@]}" https://api.github.com/repos/L337-org/johomu/releases/latest 2>/dev/null \
        | grep -o 'https://[^"]*/johomu_[^"]*_all\.deb' | head -1) || true
    if [ -n "$released_url" ] && curl -fsSL -o /tmp/released.deb "$released_url"; then
        RELEASED_DEB=/tmp/released.deb
    fi
    if [ -z "$RELEASED_DEB" ]; then
        echo "note: skipping the johomu release-upgrade scenario (no release carries a johomu package yet, or it could not be downloaded)"
    else
        echo "=== scenario: upgrade over the latest published release ($(dpkg-deb -f "$RELEASED_DEB" Version)) ==="
        seed_answers
        dpkg -i "$RELEASED_DEB" >/dev/null 2>&1 || dpkg -i "$RELEASED_DEB"
        sed -i 's/ci-test-bridge.example.com/hand-edited.example.com/' "$SETTINGS"
        sum_before=$(md5sum < "$SETTINGS")
        collectors_sum_before=$(md5sum < "$COLLECTORS")
        upgrade_and_assert_silent "release upgrade"
        [ "$(md5sum < "$SETTINGS")" = "$sum_before" ] || fail "release upgrade modified settings.yaml"
        [ "$(md5sum < "$COLLECTORS")" = "$collectors_sum_before" ] || fail "release upgrade modified collectors.yaml"
        # The venv's per-minor symlinks are created by postinst rather than shipped,
        # specifically so dpkg's cleanup of the previous version cannot resolve old
        # lib/python3.<minor>/... paths through them into the newly-unpacked tree -
        # which produced ~166 "unable to delete old directory" warnings on a release
        # upgrade.
        grep -q "unable to delete old directory" <<<"$LAST_UPGRADE_OUTPUT" \
            && { grep -c "unable to delete" <<<"$LAST_UPGRADE_OUTPUT"; fail "release upgrade printed stale-directory warnings"; }
        floor=$(dpkg-deb -f "$DEB" Depends | sed -n 's/.*python3 (>= 3\.\([0-9]*\)).*/\1/p')
        [ -n "$floor" ] || fail "could not read the python3 floor from the package's Depends:"
        for m in "$floor" $((floor + 1)) 30; do
            [ "$(readlink "/opt/johomu/venv/lib/python3.$m")" = python3 ] \
                || fail "venv lib/python3.$m is not a symlink to python3"
        done
        # preinst's venv deletion is what clears a link the old release made below the floor.
        [ ! -e "/opt/johomu/venv/lib/python3.$((floor - 1))" ] && [ ! -L "/opt/johomu/venv/lib/python3.$((floor - 1))" ] \
            || fail "venv lib/python3.$((floor - 1)), below the python3 floor, survived the upgrade"
        if [ "$CREDS_WORK" = 1 ]; then
            [ -e "$CREDSTORE/hue-user.cred" ] || fail "stored credential lost across release upgrade"
        fi
        pass "release upgrade: silent, both settings files and the credential preserved"

        # Simulate an install that predates the mqtt:/nuki: sections, regardless of whether the
        # published release already ships them: relying on a real gap between the release and
        # the current content only works until a section they both have stops being new.
        # Reconfiguring and selecting nuki must then back-fill both from the shipped examples -
        # otherwise --set-field fails ("no 'mqtt:' section found") and, worse, enabling the
        # source writes it into sources: with no nuki: block behind it, which makes
        # load_settings() raise a fatal ConfigError and stops the WHOLE service.  Both were
        # live bugs.  mqtt: is a fixed setting and nuki: a collector setting, so one is
        # stripped from each file.
        # set -e does not trigger on a failing left side of &&, so each step fails explicitly.
        strip_section() {
            awk -v section="$1" '
                skip && /^[^ \t]/ { skip = 0 }
                $0 ~ "^" section ":" { skip = 1; next }
                skip { next }
                { print }
            ' "$2" > "$2.tmp" || fail "test setup: awk failed to strip the $1: section from $2"
            cat "$2.tmp" > "$2" || fail "test setup: failed to replace $2 with the stripped copy"
            rm -f "$2.tmp"
            grep -q "^$1:" "$2" && fail "test setup: failed to strip the $1: section from $2"
            return 0
        }
        strip_section mqtt "$SETTINGS"
        strip_section nuki "$COLLECTORS"
        debconf-set-selections <<EOF
johomu johomu/sources-to-configure multiselect nuki
johomu johomu/mqtt-broker-host string ci-mqtt-broker.example.com
johomu johomu/mqtt-username string ci-mqtt-reader
johomu johomu/mqtt-password password ${MQTT_TEST_SECRET}
EOF
        out=$(dpkg-reconfigure -fnoninteractive johomu 2>&1) || { echo "$out"; fail "post-upgrade reconfigure failed"; }
        grep -q "^mqtt:" "$SETTINGS" || { echo "$out"; fail "mqtt: section not back-filled after upgrade"; }
        grep -q "^nuki:" "$COLLECTORS" || { echo "$out"; fail "nuki: section not back-filled after upgrade"; }
        grep -q "ci-mqtt-broker.example.com" "$SETTINGS" || fail "mqtt.broker_host not written after back-fill"
        # dpkg-reconfigure runs preinst as "upgrade <version>" with no unpack
        # following it, so anything preinst deletes is gone for good - an earlier
        # version of it removed the whole venv here and permanently broke the install.
        [ -x /usr/sbin/johomu-set-credential ] || fail "reconfigure destroyed the venv"
        creds_dir="$(credentials_directory_for_check)" || fail "could not decrypt the credstore for the post-upgrade check-config"
        check_status=0
        CREDENTIALS_DIRECTORY="$creds_dir" STATE_DIRECTORY=/var/lib/johomu \
            /opt/johomu/venv/bin/johomu --settings "$SETTINGS" --check-config >/dev/null \
            || check_status=$?
        rm -rf "${creds_dir:?}"
        [ "$check_status" -eq 0 ] || fail "settings no longer valid after post-upgrade reconfigure"
        pass "post-upgrade reconfigure: sections back-filled, venv intact, config still valid"

        dpkg -P johomu >/dev/null 2>&1
        pass "released-then-upgraded install purged cleanly"
    fi
fi

# --- Scenario: fresh seeded install ------------------------------------------
echo "=== scenario: fresh seeded install ==="
seed_answers_nuki
dpkg -i "$DEB" >/dev/null 2>&1 || dpkg -i "$DEB"
/opt/johomu/venv/bin/johomu --version >/dev/null || fail "--version smoke test failed"
# Each entry point is installed under its johomu name and its earlier name, and the command
# line reports the package's version under both.
# A dev build spells its suffix differently on each side (8.0.0~dev... for dpkg, 8.0.0.dev... for
# Python), so the release both start with is what is compared.
deb_version=$(dpkg-query -W -f='${Version}' johomu)
release=${deb_version%%~*}
for command in johomu send-to-influx; do
    reported=$(/opt/johomu/venv/bin/$command --version) || fail "$command --version failed"
    case "${reported##* }" in
        "$release" | "$release".dev*) ;;
        *) fail "$command --version reported '$reported', the package is $deb_version" ;;
    esac
done
for command in johomu-set-credential send-to-influx-set-credential; do
    [ -x "/opt/johomu/venv/bin/$command" ] || fail "$command is not installed in the venv"
done
# The shipped examples, as a source checkout keeps them: the collector settings beside the fixed
# ones, which is where a run with no STATE_DIRECTORY looks.
CHECK_DIR=$(mktemp -d)
cp /usr/share/johomu/example_settings.yaml "$CHECK_DIR/settings.yaml"
cp /usr/share/johomu/example_collectors.yaml "$CHECK_DIR/collectors.yaml"
# The shipped example ships nothing enabled (a bare `sources:` key with every entry
# commented out, so it parses as null) by design, so --check-config must report that
# as a failure rather than "Configuration OK".
/opt/johomu/venv/bin/johomu --check-config --settings "$CHECK_DIR/settings.yaml" >/dev/null \
    && fail "--check-config unexpectedly succeeded on the shipped examples (nothing is configured)"
# Captured rather than piped directly into grep: under this script's `set -o pipefail`, a
# pipeline reports failure if johomu exits non-zero (which it does here, by
# design) regardless of whether grep found the message - see the stream_out/stream_err
# capture pattern used just below for the same reason.
nothing_configured_err=$(/opt/johomu/venv/bin/johomu --check-config --settings "$CHECK_DIR/settings.yaml" 2>&1 >/dev/null || true)
grep -qi "no sources are configured" <<<"$nothing_configured_err" \
    || fail "expected the no-sources-configured message on the shipped examples, got: $nothing_configured_err"
# With one source enabled - the shipped hue: block's interval/db and the shipped
# influx: block's url/user/password already satisfy validate_settings() on their own
# (their values being placeholders isn't checked there, only presence), so enabling
# "hue" is the only change needed to get a clean "Configuration OK" - used below to
# prove the verdict lands on stdout.
sed -i 's/^sources:$/sources: ["hue"]/' "$CHECK_DIR/collectors.yaml"
grep -q 'sources: \["hue"\]' "$CHECK_DIR/collectors.yaml" || fail "test setup: failed to enable hue in the collectors example"
# The settings split the wrong way are refused, naming the file each belongs in.
BAD_SPLIT_DIR=$(mktemp -d)
cp "$CHECK_DIR/settings.yaml" "$BAD_SPLIT_DIR/settings.yaml"
cp "$CHECK_DIR/collectors.yaml" "$BAD_SPLIT_DIR/collectors.yaml"
printf 'sources: ["hue"]\n' >> "$BAD_SPLIT_DIR/settings.yaml"
misplaced_err=$(/opt/johomu/venv/bin/johomu --check-config --settings "$BAD_SPLIT_DIR/settings.yaml" 2>&1 >/dev/null || true)
grep -q "collectors.yaml" <<<"$misplaced_err" \
    || fail "a collector setting in settings.yaml was not refused naming collectors.yaml: $misplaced_err"
rm -rf "${BAD_SPLIT_DIR:?}"
pass "installed package: a setting in the wrong file is refused"
# Which stream carries diagnostics, asserted against the *installed* artefact rather than a
# checkout. Deliberately not done via the journal: systemd captures stdout and stderr alike, so
# a line appearing in journalctl proves it was captured, never which fd it came from. Running
# the binary directly is what distinguishes them. An invalid config is the cheapest trigger -
# it must report on stderr and leave stdout empty, since stdout is where --dump/--print put
# JSON a caller has to parse.
BAD_DIR=$(mktemp -d)
printf 'influx: {db: home, user: u, password: p}\nhue: {host: h, user: t}\n' > "$BAD_DIR/settings.yaml"
printf 'sources: [hue]\nhue: {interval: 5, db: home}\n' > "$BAD_DIR/collectors.yaml"
chmod 600 "$BAD_DIR/settings.yaml"
stream_out=$(/opt/johomu/venv/bin/johomu --check-config --settings "$BAD_DIR/settings.yaml" 2>/dev/null || true)
stream_err=$(/opt/johomu/venv/bin/johomu --check-config --settings "$BAD_DIR/settings.yaml" 2>&1 >/dev/null || true)
[ -z "$stream_out" ] || fail "diagnostics reached stdout on the installed package: $stream_out"
grep -q "Configuration error" <<<"$stream_err" || fail "diagnostics did not reach stderr on the installed package"
good_out=$(/opt/johomu/venv/bin/johomu --check-config --settings "$CHECK_DIR/settings.yaml" 2>/dev/null) \
    || fail "--check-config failed on a valid config on the installed package"
grep -q "Configuration OK" <<<"$good_out" || fail "the --check-config verdict is not on stdout on the installed package"
rm -rf "${BAD_DIR:?}" "${CHECK_DIR:?}"
pass "installed package: diagnostics on stderr, the --check-config verdict on stdout"
[ -f "$SETTINGS" ] || fail "settings.yaml not created"
[ -f "$COLLECTORS" ] || fail "collectors.yaml not created"
[ -f /usr/share/johomu/example_settings.yaml ] || fail "example not shipped under /usr/share"
[ -f /usr/share/johomu/example_collectors.yaml ] || fail "collectors example not shipped under /usr/share"
# The Nuki migration and its instructions ship beside the example, so an apt install can run
# the 5.2->5.3 data migration without cloning the repo. Asserted because the alternative
# failure is silent: the collector works fine, and the operator only discovers the script is
# missing at the point they need to rescue their history.
[ -f /usr/share/johomu/migrate-nuki-device-tag.py ] \
    || fail "the Nuki migration script is not shipped under /usr/share"
[ -x /usr/share/johomu/migrate-nuki-device-tag.py ] \
    || fail "the Nuki migration script is not executable"
[ -f /usr/share/johomu/UPGRADING.md ] || fail "UPGRADING.md is not shipped under /usr/share"
# It must never be on $PATH: a destructive, irreversible one-off that nothing should be able to
# run by accident or by tab-completion.
command -v migrate-nuki-device-tag.py >/dev/null 2>&1 \
    && fail "the Nuki migration script is on \$PATH - it must be hand-run from /usr/share only"
# It must run with the interpreter UPGRADING.md tells the operator to use. That is the venv's
# python3, not a bare one: the script needs `requests`, and this package bundles its
# dependencies rather than depending on python3-requests, so a bare python3 would fail with
# ModuleNotFoundError on any machine that does not happen to have it. --help also proves the
# script loads with no johomu import and no settings.yaml present, which is what lets it run
# against a database this host does not collect for.
/opt/johomu/venv/bin/python3 /usr/share/johomu/migrate-nuki-device-tag.py --help \
    >/dev/null 2>&1 || fail "the Nuki migration script does not run under the packaged venv python"
pass "the Nuki migration script and UPGRADING.md ship under /usr/share, off \$PATH, runnable"
# settings.yaml is deliberately NOT a conffile (see build-deb.sh) - but the
# rsyslog/logrotate config deliberately IS, since no maintainer script
# ever rewrites either. Assert exactly those two, no more, no fewer.
CONFFILES_ACTUAL="$(dpkg-deb -I "$DEB" conffiles 2>/dev/null | tr -d ' ' | sort)"
CONFFILES_EXPECTED="$(printf '%s\n' /etc/logrotate.d/johomu /etc/rsyslog.d/49-johomu.conf | sort)"
[ "$CONFFILES_ACTUAL" = "$CONFFILES_EXPECTED" ] || fail "package conffiles are '$CONFFILES_ACTUAL', expected '$CONFFILES_EXPECTED'"
grep -qw systemd < <(dpkg-deb -f "$DEB" Depends) && fail "package Depends on systemd"
grep -qw rsyslog < <(dpkg-deb -f "$DEB" Recommends) || fail "package does not Recommend rsyslog"
grep -qw logrotate < <(dpkg-deb -f "$DEB" Recommends) || fail "package does not Recommend logrotate"
# Captured via command substitution, not a live pipe into `grep -q`: dpkg -L
# prints thousands of lines, the /etc/... entries sort near the start, and
# grep -q exits as soon as it finds a match - closing its end of the pipe
# while dpkg -L is still mid-write. Under this script's `set -o pipefail`,
# the resulting SIGPIPE on dpkg -L's side registers as a pipeline failure
# regardless of whether grep actually matched, making `dpkg -L ... | grep -q`
# fail close to every time for an early match. Capturing first avoids it.
INSTALLED_FILES="$(dpkg -L johomu)"
# A here-string, not a pipe from echo - grep reads it as a temp file/fd, with
# no live producer process on the other end that an early match could SIGPIPE.
grep -qx /etc/rsyslog.d/49-johomu.conf <<< "$INSTALLED_FILES" || fail "rsyslog config not shipped"
grep -qx /etc/logrotate.d/johomu <<< "$INSTALLED_FILES" || fail "logrotate config not shipped"
if command -v rsyslogd >/dev/null 2>&1; then
    # Unlike logrotate -d -f below, rsyslogd -N1's exit code is reliable
    # (verified: 0 for a valid config, 1 for a genuinely broken one) - use
    # that directly rather than matching output text, which a review
    # correctly flagged as fragile (a clean run's own summary can legitimately
    # contain the substring "error", e.g. "0 errors"). The "&& ... || ..."
    # form (not a bare `rsyslogd -N1`) is required under this script's
    # `set -e`: a bare nonzero exit here would silently kill the whole
    # script before reaching fail() at all, exactly like the logrotate bug
    # below.
    RSYSLOG_CHECK="$(rsyslogd -N1 2>&1)" && RSYSLOG_OK=1 || RSYSLOG_OK=0
    [ "$RSYSLOG_OK" = 1 ] || fail "shipped rsyslog config fails validation: $RSYSLOG_CHECK"
else
    echo "rsyslogd not installed - skipping rsyslog config validation"
fi
if command -v logrotate >/dev/null 2>&1; then
    # logrotate -d -f's *exit code* is not reliable either way - verified it
    # returns 0 for a genuinely broken directive (prints "error: ..." instead
    # of failing), AND observed it return 1 for a perfectly valid config
    # (varies with logrotate version/prior state) - so the exit status must be
    # neutralised (|| true) rather than left to run bare under this script's
    # `set -e`, or a nonzero-on-success run silently kills the whole suite
    # with no fail() message at all. Check the output text, not the status.
    # logrotate needs the file to exist to say anything useful about rotating it. Created and
    # then removed again, because leaving it behind breaks everything downstream: touch runs as
    # root, so the file is root:root 0644, and rsyslog drops privileges ($PrivDropToUser syslog
    # on Debian/Ubuntu) so it can never open it. The rule's `stop` still applies, so the
    # service's lines are then dropped from the shared syslog *as well* - silently, with only
    # "action 'action-0-builtin:omfile' suspended" in rsyslog's own journal to show for it.
    # Reproduced exactly that way in an ubuntu:24.04 systemd container while chasing a CI
    # failure. On a real install nothing creates this file: rsyslog makes it syslog:adm 0640.
    touch /var/log/johomu.log
    logrotate -d -f /etc/logrotate.d/johomu >/tmp/logrotate-check.out 2>&1 || true
    rm -f /var/log/johomu.log
    # Anchored on the actual "error:" prefix logrotate uses for a genuine
    # parse/permission failure (verified directly), not a bare substring -
    # a success run could otherwise false-positive on unrelated text
    # containing "error" (e.g. a future version's own summary line).
    grep -q "^error:" /tmp/logrotate-check.out && fail "shipped logrotate config fails to parse: $(cat /tmp/logrotate-check.out)"
else
    echo "logrotate not installed - skipping logrotate config validation"
fi
[ "$(stat -c '%U:%G %a' "$SETTINGS")" = "root:johomu 640" ] || fail "settings.yaml is $(stat -c '%U:%G %a' "$SETTINGS"), not root:johomu 640"
[ "$(stat -c '%U:%G' "$COLLECTORS")" = "johomu:johomu" ] || fail "collectors.yaml is owned by $(stat -c '%U:%G' "$COLLECTORS"), not the service user"
[ "$(stat -c '%U' /opt/johomu)" = root ] || fail "/opt/johomu not root-owned"
# Only what the package installed: the bytecode Python has cached by now takes the umask of
# whoever ran johomu as root.  And only its own paths: dpkg -L also lists the directories it
# shares, such as /opt, whose modes are the system's.
writable="$(dpkg -L johomu | grep johomu | while IFS= read -r path; do
    [ -L "$path" ] || find "$path" -maxdepth 0 \( -perm /022 -o ! -user root \)
done)"
[ -z "$writable" ] || fail "someone other than root can change the package's files: $writable"
# abi3 extensions (cryptography, via the mcp SDK's pyjwt[crypto]) ship one wheel
# per architecture whose .so name carries no architecture tag, so payload.sh
# stages both as <name>.so.<arch> and postinst links the host's own. Assert the
# whole chain, because every link in it fails silently: both variants present in
# the package, the link created, pointing at THIS host's architecture, and - the
# one that actually matters - the module importable by the venv's interpreter.
SP=/opt/johomu/venv/lib/python3/site-packages
RUST_SO="$SP/cryptography/hazmat/bindings/_rust.abi3.so"
for a in x86_64 aarch64; do
    [ -f "$RUST_SO.$a" ] || fail "abi3 variant for $a missing from the installed package"
done
case "$(dpkg --print-architecture)" in
    amd64) want=x86_64 ;;
    arm64) want=aarch64 ;;
    *) want="" ;;
esac
if [ -n "$want" ]; then
    [ -L "$RUST_SO" ] || fail "postinst did not create the abi3 symlink for $(dpkg --print-architecture)"
    [ "$(readlink "$RUST_SO")" = "_rust.abi3.so.$want" ] \
        || fail "abi3 symlink points at $(readlink "$RUST_SO"), expected _rust.abi3.so.$want"
    /opt/johomu/venv/bin/python3 -c "import cryptography.exceptions" \
        || fail "cryptography not importable from the installed venv"
    # The real point of all of it: the mcp SDK imports cryptography unconditionally,
    # so this is what would have failed at service start.
    /opt/johomu/venv/bin/python3 -c "import mcp.server.mcpserver" \
        || fail "mcp SDK not importable from the installed venv"
    # cffi is per-minor rather than abi3, and only the running interpreter's variant
    # can be proven here - the build fails if any of the matrix is missing.
    /opt/johomu/venv/bin/python3 -c "import _cffi_backend" \
        || fail "_cffi_backend not importable from the installed venv"
    pass "abi3/compiled extensions: both variants shipped, correct one linked, mcp SDK imports"
else
    echo "architecture $(dpkg --print-architecture) has no staged abi3 variant - skipping"
fi
/opt/johomu/venv/bin/python3 - <<PYEOF
import yaml
with open("$SETTINGS", encoding="utf8") as f:
    data = yaml.safe_load(f)
assert data["hue"]["host"] == "ci-test-bridge.example.com", data["hue"]["host"]
assert data["mqtt"]["broker_host"] == "ci-mqtt-broker.example.com", data["mqtt"]["broker_host"]
assert data["mqtt"]["username"] == "ci-mqtt-reader", data["mqtt"]["username"]
PYEOF
if [ "$CREDS_WORK" = 1 ]; then
    [ -e "$CREDSTORE/hue-user.cred" ] || fail "hue-user credential not migrated"
    [ -e "$CREDSTORE/mqtt-password.cred" ] || fail "mqtt-password credential not migrated"
    [ -e "$CREDSTORE/mcp-password.cred" ] || fail "mcp-password credential not migrated"
    grep -q "stored in systemd-creds" "$SETTINGS" || fail "hue.user not rewritten to the sentinel"
    # MCP enabled end to end: public_url + user in settings.yaml (password is a
    # credential, migrated to the credstore above, not in plaintext here).
    /opt/johomu/venv/bin/python3 - <<PYEOF || fail "MCP block not applied when systemd-creds works"
import yaml
d = yaml.safe_load(open("$SETTINGS", encoding="utf8"))
assert d["mcp"]["public_url"] == "https://ci-mcp.example.org", d["mcp"]["public_url"]
assert d["mcp"]["user"] == "ci-mcp-user", d["mcp"]["user"]
PYEOF
else
    # systemd-creds unavailable (systemd < 250): postinst cannot store
    # mcp-password, so on this fresh enable it reverts the username to leave a
    # cleanly *disabled* block rather than the fatal user-without-password. Assert
    # exactly that - mcp.user blank and settings.yaml still valid - matching the
    # relaxed-credential-assertions contract in this script's header.
    /opt/johomu/venv/bin/python3 - <<PYEOF || fail "MCP not cleanly disabled when systemd-creds is unavailable"
import yaml
d = yaml.safe_load(open("$SETTINGS", encoding="utf8"))
assert not d.get("mcp", {}).get("user"), "mcp.user should be reverted when mcp-password can't be stored"
PYEOF
    STATE_DIRECTORY=/var/lib/johomu /opt/johomu/venv/bin/johomu --check-config --settings "$SETTINGS" >/dev/null 2>&1 \
        || fail "settings invalid after MCP disabled-on-no-creds"
fi
# The seeded MCP secret must not leak into settings.yaml or debconf's database.
# -F (literal) and -- (end of options), like the assert_secret_absent helper: the
# secret is arbitrary text, so it must never be treated as a regex or a flag.
grep -qF -- "$MCP_TEST_SECRET" "$SETTINGS" && fail "MCP password leaked into settings.yaml"
grep -rqF -- "$MCP_TEST_SECRET" /var/cache/debconf/ && fail "MCP password left in debconf database"
assert_secret_absent "$SETTINGS"
assert_secret_absent /var/cache/debconf/
pass "fresh install: fields applied (incl. shared mqtt + mcp blocks), credentials migrated, secrets cleared everywhere"

# johomu run by hand, by name and with no options, checks the service's own files: the fixed
# settings in /etc, and the collector settings and controls in the state directory.  Run as
# root, it does its work as the service user, so nothing it leaves there is owned by root.
echo "=== scenario: johomu run by hand on the installed package ==="
[ "$(command -v johomu)" = /usr/sbin/johomu ] || fail "johomu is not on PATH as /usr/sbin/johomu: $(command -v johomu || echo none)"
creds_dir="$(credentials_directory_for_check)" || fail "could not decrypt the credentials for the hand check"
hand_status=0
hand_out=$(cd / && CREDENTIALS_DIRECTORY="$creds_dir" johomu --check-config 2>&1) || hand_status=$?
rm -rf "${creds_dir:?}"
for expected in "Checking the fixed settings in $SETTINGS" "Checking the collector settings in $COLLECTORS" \
    "Checking the controls stored in /var/lib/johomu/controls" "running as 'johomu' rather than root"; do
    grep -qF "$expected" <<<"$hand_out" || { echo "$hand_out"; fail "johomu --check-config by hand did not say: $expected"; }
done
[ "$hand_status" -eq 0 ] || { echo "$hand_out"; fail "johomu --check-config by hand failed on the installed configuration"; }
root_owned=$(find /var/lib/johomu -user root 2>/dev/null)
[ -z "$root_owned" ] || fail "a hand run as root left files owned by root in the state directory: $root_owned"
# A settings file somewhere else keeps its own layout: the package's state directory is not used.
OWN_DIR=$(mktemp -d)
cp /usr/share/johomu/example_settings.yaml "$OWN_DIR/settings.yaml"
chmod 600 "$OWN_DIR/settings.yaml"
own_out=$(cd / && johomu --check-config --settings "$OWN_DIR/settings.yaml" 2>&1 || true)
grep -qF "Checking the collector settings in $OWN_DIR/collectors.yaml" <<<"$own_out" \
    || { echo "$own_out"; fail "a settings file outside /etc/johomu did not keep its collector settings beside it"; }
rm -rf "${OWN_DIR:?}"
pass "johomu by hand: on PATH, checks the service's own files, says which, and leaves nothing owned by root"

# The same check with nothing decrypted for it, as an administrator would run it: the stored
# credentials are systemd's to decrypt, so the check runs under systemd as the service does.
# Where systemd is not running it cannot, and must fail saying so rather than pass or blame
# the configuration.
if [ "$CREDS_WORK" = 1 ] && compgen -G "$CREDSTORE/*.cred" >/dev/null; then
    echo "=== scenario: johomu --check-config by hand with stored credentials ==="
    plain_status=0
    plain_out=$(cd / && env -u CREDENTIALS_DIRECTORY johomu --check-config 2>&1) || plain_status=$?
    grep -qF "checking under systemd as the service runs" <<<"$plain_out" \
        || { echo "$plain_out"; fail "a hand check with stored credentials did not run under systemd"; }
    if [ "$HAVE_SYSTEMD" = 1 ]; then
        [ "$plain_status" -eq 0 ] || { echo "$plain_out"; fail "the hand check under systemd failed on the installed configuration"; }
        grep -qxF "Configuration OK" <<<"$plain_out" || { echo "$plain_out"; fail "the hand check under systemd gave no verdict"; }
        pass "johomu --check-config by hand: stored credentials decrypted by systemd for the check"
    else
        [ "$plain_status" -ne 0 ] || { echo "$plain_out"; fail "a hand check that could not reach systemd reported success"; }
        grep -qF "the check under systemd exited with status" <<<"$plain_out" \
            || grep -qF "could not run the check under systemd" <<<"$plain_out" \
            || { echo "$plain_out"; fail "a hand check that could not reach systemd did not say so"; }
        pass "johomu --check-config by hand without systemd: fails saying it could not run under systemd"
    fi
fi

# --- Scenario: plain upgrade is silent and touches nothing -------------------
echo "=== scenario: plain upgrade (interactive frontend, hand-edited config) ==="
sed -i 's/ci-test-bridge.example.com/hand-edited.example.com/' "$SETTINGS"
sum_before=$(md5sum < "$SETTINGS")
upgrade_and_assert_silent "plain upgrade"
[ "$(md5sum < "$SETTINGS")" = "$sum_before" ] || fail "plain upgrade modified settings.yaml"
grep -q "was not running" <<<"$LAST_UPGRADE_OUTPUT" || fail "expected the not-running upgrade message"
pass "plain upgrade: no prompts, no warnings, settings.yaml untouched"

# --- Scenario: a running service is restarted on upgrade ---------------------
if [ "$HAVE_SYSTEMD" = 1 ]; then
    echo "=== scenario: restart-on-upgrade ==="
    # $SETTINGS was seeded (not the shipped example, which is empty) by the "fresh
    # seeded install" scenario above - hue and nuki are enabled against fake-but-
    # present endpoints, which pass validation and simply fail/retry with backoff,
    # so the service stays active without any real InfluxDB or bridge behind it.
    systemctl enable --now johomu >/dev/null 2>&1
    sleep 3
    systemctl is-active --quiet johomu || fail "service did not stay active on the seeded config"
    # The seeded settings.yaml has the MCP server enabled, so - when systemd-creds
    # actually migrated its password - it must be listening on its loopback port
    # under the FULL systemd sandbox: the hardening directives plus
    # LoadCredentialEncrypted decrypting mcp-password. This is the real test that
    # the hardened unit doesn't break the project's first network-facing server;
    # the unauthenticated OAuth-metadata endpoint is enough to prove it bound.
    if [ "$CREDS_WORK" = 1 ]; then
        mcp_up=0
        for _ in $(seq 1 15); do
            if curl -fsS http://127.0.0.1:8420/.well-known/oauth-authorization-server >/dev/null 2>&1; then
                mcp_up=1; break
            fi
            sleep 1
        done
        [ "$mcp_up" = 1 ] || fail "MCP server did not bind 127.0.0.1:8420 under the hardened systemd unit"
        pass "MCP server bound and served OAuth metadata under the hardened systemd sandbox"

        # Binding is not the same as being able to keep state, and that gap hid a real bug:
        # the service runs as johomu while /etc/johomu is root-owned 755, so
        # the OAuth state file - and the .tmp its atomic write needs beside it - could never
        # be created. save() logs the failure and carries on by design, so nothing crashed
        # and nothing failed a test; the only symptom was a connected MCP client having to
        # re-authorize after every restart, which an operator meets at upgrades.
        #
        # So assert the directory the service can actually write, with the ownership and mode
        # systemd's StateDirectory= is supposed to give it. The file itself only appears once
        # a client registers, which this suite has no client to do - the writability of the
        # directory is the property that was missing, and it is what the unit now provides.
        STATE_DIR=/var/lib/johomu
        [ -d "$STATE_DIR" ] || fail "systemd did not create $STATE_DIR from StateDirectory="
        [ "$(stat -c %U "$STATE_DIR")" = "johomu" ] \
            || fail "$STATE_DIR is owned by $(stat -c %U "$STATE_DIR"), not the service user"
        [ "$(stat -c %a "$STATE_DIR")" = "700" ] \
            || fail "$STATE_DIR is mode $(stat -c %a "$STATE_DIR"), expected 700 - it holds tokens"
        # The check that would have caught the bug: can the service user actually create a
        # file there? Tested as the service user, not as root, since root could write either
        # way. Skipped rather than failed where neither runuser nor su is available - the
        # ownership and mode assertions above already cover it, and a guard that fails for a
        # missing tool is one someone switches off.
        if command -v runuser >/dev/null 2>&1; then
            as_service_user() { runuser -u johomu -- "$@"; }
        elif command -v su >/dev/null 2>&1; then
            as_service_user() { su -s /bin/sh johomu -c "$*"; }
        else
            as_service_user() { return 127; }
        fi
        if as_service_user touch "$STATE_DIR/.write-probe" 2>/dev/null; then
            rm -f "$STATE_DIR/.write-probe"
            pass "the service user can persist OAuth state in $STATE_DIR (0700, correctly owned)"
        elif [ "$?" = 127 ]; then
            echo "  SKIP: no runuser/su available to probe the write as the service user" >&2
        else
            fail "the service user cannot create a file in $STATE_DIR - OAuth state will not persist"
        fi

        # And /etc must NOT have been loosened to achieve it: the state moved out precisely so
        # the service user does not get write access to the directory holding settings.yaml
        # and the credential store.
        [ "$(stat -c %U /etc/johomu)" = "root" ] \
            || fail "/etc/johomu is no longer root-owned - the state file should have moved, not /etc opened up"
        pass "/etc/johomu stayed root-owned"
    fi
    # Nothing was *lost* by moving diagnostics to stderr: the journal must still capture them.
    # This deliberately does not claim to prove *which* stream they came from - systemd captures
    # stdout and stderr alike, so journalctl cannot distinguish them. The stream itself is
    # asserted directly against the installed binary in the fresh-install scenario above, and by
    # unit tests. What this adds is that the service, under its real unit and sandbox, still
    # reaches the journal at all - which is the half that config-file reasoning cannot settle.
    # Captured then matched from a here-string, following the dpkg -L precedent above: under this
    # script's `set -o pipefail`, `journalctl | grep -q` can register a pipeline failure when an
    # early match closes grep's end and journalctl takes SIGPIPE mid-write, regardless of whether
    # it matched. The startup banner is near the front of the unit's log, so that is the likely
    # case, not the unlikely one.
    journal_ok=0
    for _ in $(seq 1 10); do
        service_journal="$(journalctl -u johomu --no-pager 2>/dev/null || true)"
        if grep -q "Starting johomu" <<< "$service_journal"; then
            journal_ok=1; break
        fi
        sleep 1
    done
    [ "$journal_ok" = 1 ] || fail "journalctl captured no startup line from the running service"
    pass "journal still captures the service's log output"
    # And the same lines must still reach the rsyslog-managed logfile, where present. rsyslog
    # is only a Recommends:, so absence is not a failure - a missing *rule* would be.
    # The rsyslog-to-logfile route. postinst does `systemctl try-restart rsyslog` on every
    # configure, which is deliberately a no-op when rsyslog is stopped - so in this suite, which
    # installs, upgrades and purges the package repeatedly, rsyslogd can legitimately be running
    # from *before* the current conffile was laid down and will not have read it. The test has to
    # establish its own precondition: restart rsyslog, not merely start it, so the shipped rule is
    # certainly loaded before asserting anything about it.
    if command -v rsyslogd >/dev/null 2>&1; then
        systemctl restart rsyslog >/dev/null 2>&1 || true
        sleep 2
    fi
    # Then prove journald -> syslog forwarding empirically rather than reading it out of config:
    # the socket can exist while ForwardToSyslog=no leaves it unused. systemd-cat puts a line in
    # the journal under a unique tag; if that reaches syslog, forwarding works here and any
    # subsequent failure of our own rule is ours.
    journald_forward=no
    if pgrep -x rsyslogd >/dev/null 2>&1; then
        probe_tag="stiprobe$$"
        systemd-cat -t "$probe_tag" echo "forwarding probe" 2>/dev/null || true
        for _ in $(seq 1 10); do
            # -r over files, no pipe, so no SIGPIPE hazard.
            if grep -rqs "$probe_tag" /var/log/syslog /var/log/messages 2>/dev/null; then
                journald_forward=yes; break
            fi
            sleep 1
        done
    fi
    if [ "$journald_forward" = "yes" ]; then
        systemctl restart johomu >/dev/null 2>&1 || true
        log_ok=0
        for _ in $(seq 1 15); do
            if grep -q "Starting johomu" /var/log/johomu.log 2>/dev/null; then
                log_ok=1; break
            fi
            sleep 1
        done
        if [ "$log_ok" = 1 ]; then
            pass "rsyslog routes the service's logging to /var/log/johomu.log"
        else
            # Every line guarded: this block only runs when something is already wrong, and under
            # `set -euo pipefail` an unguarded `grep -c` on an empty file or `grep -o` with no match
            # exits 1 and takes the run down mid-dump - which previously stopped the output before
            # the useful part.
            echo "  logfile: $(ls -l /var/log/johomu.log 2>&1 || true)"
            echo "  logfile lines: $(wc -l < /var/log/johomu.log 2>/dev/null || echo 0)"
            journal_json="$(journalctl -u johomu -o json --no-pager -n 1 2>/dev/null || true)"
            echo "  identifier: $(grep -o '"SYSLOG_IDENTIFIER":"[^"]*"' <<< "$journal_json" | head -1 || true)"
            # Count OUR lines specifically - syslog renders them as "johomu[pid]:" - not any
            # line merely mentioning the string, which also matches systemd's own unit messages and
            # made an earlier version of this dump misleading.
            echo "  our lines in syslog: $(grep -c 'johomu\[' /var/log/syslog 2>/dev/null || echo 0)"
            echo "  any mention in syslog: $(grep -c 'johomu' /var/log/syslog 2>/dev/null || echo 0)"
            echo "  rsyslog loaded our rule: $(pgrep -x rsyslogd >/dev/null 2>&1 && echo 'rsyslogd running' || echo 'rsyslogd absent')"
            fail "/var/log/johomu.log captured no startup line although journald->syslog forwarding was proven working"
        fi
    else
        echo "note: NOT VERIFIED - journald->syslog forwarding is not active here" \
             "(rsyslogd=$(pgrep -x rsyslogd >/dev/null 2>&1 && echo running || echo 'not running'))," \
             "so the logfile route cannot be exercised. Independent of the stdout/stderr split."
    fi
    # The log-line wait above (and the restart it follows, when the journald_forward branch
    # ran) only proves the process started - not that the unit has finished the activating ->
    # active transition. Wait for "active" specifically, so the MainPID recorded below is the
    # settled process and the upgrade starts from the state this scenario is about.
    active_ok=0
    for _ in $(seq 1 15); do
        if systemctl is-active --quiet johomu; then
            active_ok=1; break
        fi
        sleep 1
    done
    [ "$active_ok" = 1 ] || fail "service did not reach 'active' before the restart-on-upgrade scenario (state: $(systemctl is-active johomu 2>&1 || true))"
    pid_before=$(systemctl show -p MainPID --value johomu)
    SERVICE_DIAG_SINCE="$(date '+%Y-%m-%d %H:%M:%S')"
    upgrade_and_assert_silent "upgrade with running service"
    grep -q "has been restarted" <<<"$LAST_UPGRADE_OUTPUT" || fail "expected the restarted upgrade message"
    systemctl is-active --quiet johomu || fail "service not active after restart-on-upgrade"
    pid_after=$(systemctl show -p MainPID --value johomu)
    [ "$pid_before" != "$pid_after" ] || fail "MainPID unchanged - service was not actually restarted"
    # preinst stops the service before removing the venv and leaves a marker for postinst;
    # one left behind would make a later configure start a service the operator stopped.
    [ ! -e /run/johomu.restart-after-upgrade ] || fail "preinst's restart marker was left behind after the upgrade"
    SERVICE_DIAG_SINCE=""
    pass "restart-on-upgrade: service restarted (pid $pid_before -> $pid_after) and active"

    # The restart above passes whether or not the old process was stopped before preinst
    # removed the venv, and the window in which it runs on without its code is too short to
    # catch from outside. So run this package's preinst on its own, with an `rm` shim in front
    # of the real one that records the unit's state at the moment the venv is removed: it
    # must already be inactive then, with the marker left for postinst, and the upgrade that
    # follows must start the service again from that marker alone. Run twice: from "active",
    # and from "activating" - the unit waiting out RestartSec after a crash, which is still a
    # service the operator expects back.
    echo "=== scenario: preinst stops a running service before removing its code ==="
    ctrl="$(mktemp -d)"
    dpkg-deb -e "$DEB" "$ctrl/control"
    mkdir "$ctrl/shim"
    cat > "$ctrl/shim/rm" <<SHIM
#!/bin/sh
if [ "\$*" = "-rf /opt/johomu/venv" ]; then
    systemctl is-active johomu > "$ctrl/state-at-rm" 2>&1 || true
fi
exec "$(command -v rm)" "\$@"
SHIM
    chmod 755 "$ctrl/shim/rm"
    for from in active activating; do
        SERVICE_DIAG_SINCE="$(date '+%Y-%m-%d %H:%M:%S')"
        systemctl is-active --quiet johomu || fail "service not active before the preinst check ($from)"
        if [ "$from" = activating ]; then
            systemctl kill -s KILL johomu
            for _ in $(seq 1 20); do
                [ "$(systemctl is-active johomu 2>&1 || true)" = activating ] && break
                sleep 0.1
            done
            state="$(systemctl is-active johomu 2>&1 || true)"
            [ "$state" = activating ] || fail "could not put the unit in its restart wait (state '$state')"
        fi
        rm -f "$ctrl/state-at-rm"
        preinst_out="$(PATH="$ctrl/shim:$PATH" sh "$ctrl/control/preinst" upgrade "$(dpkg-deb -f "$DEB" Version)" 2>&1)" \
            || { echo "$preinst_out"; fail "preinst upgrade failed ($from)"; }
        [ -e "$ctrl/state-at-rm" ] || fail "preinst did not remove the venv through rm -rf as the shim expects ($from)"
        state="$(cat "$ctrl/state-at-rm")"
        [ "$state" = inactive ] || fail "preinst removed the venv with the service '$state', starting from '$from' - it must stop it first"
        [ -e /run/johomu.restart-after-upgrade ] || fail "preinst stopped the service but left no marker for postinst ($from)"
        upgrade_and_assert_silent "upgrade after preinst stopped the service ($from)"
        grep -q "has been restarted" <<<"$LAST_UPGRADE_OUTPUT" || fail "expected the restarted upgrade message after preinst stopped the service ($from)"
        systemctl is-active --quiet johomu || fail "service not started again after preinst stopped it ($from)"
        [ ! -e /run/johomu.restart-after-upgrade ] || fail "postinst left the restart marker behind ($from)"
        SERVICE_DIAG_SINCE=""
        pass "preinst stops the service before removing the venv, from '$from', and postinst starts it again"
        # Settle before the next round, as above, so its kill lands on a running process.
        for _ in $(seq 1 15); do systemctl is-active --quiet johomu && break; sleep 1; done
        sleep 2
    done
    rm -rf "$ctrl"
else
    echo "note: skipping restart-on-upgrade scenario (systemd not running here)"
fi

# --- Scenario: reconfigure applies answers; stored creds satisfy blank secrets
echo "=== scenario: dpkg-reconfigure ==="
out=$(dpkg-reconfigure -fnoninteractive johomu 2>&1) || { echo "$out"; fail "reconfigure failed"; }
if [ "$CREDS_WORK" = 1 ]; then
    grep -qi "Hue not fully configured" <<<"$out" && { echo "$out"; fail "reconfigure warned despite stored hue-user credential"; }
    # The blank mqtt-password prompt must likewise be satisfied by the stored
    # credential (the shared-block analogue of the hue assertion above).
    grep -qi "Nuki not fully configured" <<<"$out" && { echo "$out"; fail "reconfigure warned despite stored mqtt-password credential"; }
    # InfluxDB itself was fully configured (and its credential stored) during
    # the fresh seeded install above, now that a reachable stub answers
    # --detect-influx-version - so the blank secret prompt on this reconfigure
    # must fall back to the stored credential too, the same as hue/mqtt just
    # above, not warn as if nothing had ever been provided.
    grep -qi "InfluxDB user/org or password/token not provided" <<<"$out" \
        && { echo "$out"; fail "reconfigure warned despite stored InfluxDB credential"; }
else
    # Without systemd-creds, the fresh install's credential storage itself
    # failed (set_secret records that as CLI_FAILED, which keeps INFLUX_OK
    # unset regardless of detection succeeding), so InfluxDB was genuinely
    # never configured - the "not provided" warning is the correct, expected
    # outcome here, matching the relaxed-credential-assertions contract in
    # this script's header.
    grep -qi "InfluxDB user/org or password/token not provided" <<<"$out" \
        || { echo "$out"; fail "expected the engaged-but-incomplete InfluxDB warning on reconfigure"; }
fi
# Reconfigure (unlike an upgrade) deliberately re-asserts debconf's answers.
grep -q "ci-test-bridge.example.com" "$SETTINGS" || fail "reconfigure did not re-apply hue-host"
# The MCP block must survive reconfigure with the (blank-on-reconfigure) password
# satisfied by the stored mcp-password.cred: public_url/user are required strings
# that persist and pre-fill, so the server stays configured, not disabled. This is
# the password-only-rotation / blank-secret case that must not un-configure it.
if [ "$CREDS_WORK" = 1 ]; then
    grep -qi "MCP server not fully configured" <<<"$out" && { echo "$out"; fail "reconfigure un-configured MCP despite stored mcp-password and persisted url/user"; }
    grep -q "https://ci-mcp.example.org" "$SETTINGS" || fail "reconfigure did not keep mcp.public_url"
    grep -q "ci-mcp-user" "$SETTINGS" || fail "reconfigure did not keep mcp.user (required string must persist)"
fi
if [ "$HAVE_SYSTEMD" = 1 ]; then
    grep -q "service restarted to apply the new configuration" <<<"$out" \
        || { echo "$out"; fail "reconfigure did not report restarting the running service"; }
fi
pass "reconfigure: answers re-applied (incl. MCP), stored credential satisfied the blank secret"

if [ "$CREDS_WORK" = 1 ]; then
    # Migrate an InfluxDB token via the CLI (as an admin would), then
    # reconfigure with a changed URL and a blank secret: the stored token must
    # satisfy the secret requirement (no warning, auto-enable unblocked) AND
    # the new URL must still be applied - not silently dropped.
    printf 'ci-test-influx-token' | /usr/sbin/johomu-set-credential influx-token >/dev/null
    debconf-set-selections <<'EOF'
johomu johomu/influx-url string http://influx-changed.example.com:8086
EOF
    out=$(dpkg-reconfigure -fnoninteractive johomu 2>&1) || { echo "$out"; fail "reconfigure with stored token failed"; }
    grep -qi "not provided - skipping" <<<"$out" && { echo "$out"; fail "stored influx-token did not satisfy the blank secret"; }
    # --ensure-influx-storage is expected to fail here (the URL points at
    # nothing) - but it must fail on the *connection*, never on decrypting
    # its own stored credential. On systemd 250-253 (e.g. Raspberry Pi OS
    # bookworm, 252) an un-named `systemd-creds decrypt` derives the expected
    # credential name from the input filename WITHOUT stripping ".cred"
    # (only >= 254 strips it) and refuses the mismatch - a real-world 4.1
    # regression this assertion pins down on any such host.
    grep -qi "decrypt failed" <<<"$out" && { echo "$out"; fail "stored credential could not be decrypted by the CLI"; }
    grep -q "http://influx-changed.example.com:8086" "$SETTINGS" || fail "changed influx URL not applied alongside a stored token"
    pass "reconfigure: stored influx-token satisfied the blank secret and the changed URL was applied"

    # Rotation: a new secret with the identity left blank must re-encrypt the
    # stored credential (the common "new token, same org" case), not be
    # silently dropped.
    sum_cred=$(md5sum < "$CREDSTORE/influx-token.cred")
    debconf-set-selections <<'EOF'
johomu johomu/influx-secret password ci-rotated-token
EOF
    out=$(dpkg-reconfigure -fnoninteractive johomu 2>&1) || { echo "$out"; fail "token-rotation reconfigure failed"; }
    [ "$(md5sum < "$CREDSTORE/influx-token.cred")" != "$sum_cred" ] || fail "secret entered with blank identity did not rotate the stored token"
    pass "reconfigure: a new secret alone rotates the stored influx-token"
fi

# --- Scenario: per-source questions are visible at debconf's default priority
echo "=== scenario: question visibility at priority high ==="
# teletype frontend at priority high (debconf's default threshold): blank the
# three InfluxDB prompts, pick "1" (hue) at the multiselect, blank the rest.
out=$(on_teletype $'\n\n\n1\n\n\n\n\n\n' dpkg-reconfigure -p high johomu) || true
assert_teletype_used "$out" "question visibility, hue selected"
grep -q "Hue bridge hostname" <<<"$out" || { echo "$out"; fail "hue-host not shown at priority high"; }
grep -q "Hue bridge username" <<<"$out" || fail "hue-user not shown at priority high"
grep -q "Temperature units" <<<"$out" || fail "hue-temperature-units not shown at priority high"
# The conditional shared-MQTT-block questions must NOT appear when no
# MQTT-based source is selected - the regression guard for the conditional
# gating (a non-MQTT install being prompted for a broker it doesn't have).
grep -q "MQTT broker" <<<"$out" && { echo "$out"; fail "mqtt questions shown without an MQTT source selected"; }
pass "per-source questions appear at priority high; mqtt questions correctly absent"

# Same frontend/priority, selecting nuki (choice 9) instead: the three
# shared-MQTT-block questions must now all be shown.
out=$(on_teletype $'\n\n\n9\n\n\n\n\n\n' dpkg-reconfigure -p high johomu) || true
assert_teletype_used "$out" "question visibility, nuki selected"
grep -q "MQTT broker hostname" <<<"$out" || { echo "$out"; fail "mqtt-broker-host not shown at priority high with nuki selected"; }
grep -q "MQTT broker username" <<<"$out" || fail "mqtt-username not shown at priority high with nuki selected"
grep -q "MQTT broker password" <<<"$out" || fail "mqtt-password not shown at priority high with nuki selected"
pass "shared mqtt questions appear at priority high when an MQTT source is selected"

# --- Scenario: incoherent MQTT auth is not auto-enabled ----------------------
# A username with no password material would auto-enable straight into an
# authenticated connect with an empty password - a guaranteed CONNACK-rejection
# retry loop. Placed last (before purge) because it has to remove the stored
# credential to reach the guard; --remove is used rather than deleting the file,
# so the drop-in is regenerated first (a drop-in referencing a missing .cred
# hard-fails unit startup with 243/CREDENTIALS).
echo "=== scenario: incoherent MQTT auth (username, no password) ==="
if [ "$CREDS_WORK" = 1 ]; then
    /usr/sbin/johomu-set-credential mqtt-password --remove >/dev/null
fi
debconf-set-selections <<'EOF'
johomu johomu/sources-to-configure multiselect nuki
johomu johomu/mqtt-broker-host string ci-mqtt-broker.example.com
johomu johomu/mqtt-username string ci-mqtt-reader
johomu johomu/mqtt-password password
EOF
out=$(dpkg-reconfigure -fnoninteractive johomu 2>&1) || { echo "$out"; fail "incoherent-auth reconfigure failed"; }
grep -qi "username given without a password" <<<"$out" \
    || { echo "$out"; fail "expected the incoherent-auth warning instead of auto-enabling"; }
pass "incoherent MQTT auth warns instead of auto-enabling"

# --- Scenario: purge -----------------------------------------------------------
echo "=== scenario: purge ==="
purge_out=$(dpkg -P johomu 2>&1) || { echo "$purge_out"; fail "dpkg -P johomu failed"; }
# A directory the package alone owns but cannot empty is reported by dpkg as "not empty so not
# removed".  Every such warning is listed rather than only the one that prompted this check,
# the unit's directory under /lib on Debian 13, so a new one is seen too.
grep -q "not empty so not removed" <<<"$purge_out" \
    && { grep "not empty so not removed" <<<"$purge_out"; fail "purge left directories it owns behind"; }
[ ! -e /etc/johomu ] || fail "/etc/johomu survived purge"
# systemd removes a StateDirectory only on `systemctl clean`, never on package removal, so
# postrm has to take it - it holds OAuth client registrations and hashed refresh tokens, which
# must not outlive the package.
[ ! -e /var/lib/johomu ] || fail "/var/lib/johomu survived purge (OAuth state)"
[ ! -e /etc/systemd/system/johomu.service.d ] || fail "systemd drop-in directory survived purge"
getent passwd johomu >/dev/null 2>&1 && fail "service user survived purge"
if [ "$HAVE_SYSTEMD" = 1 ]; then
    systemctl is-active --quiet johomu 2>/dev/null && fail "service still active after purge"
fi
grep -q . < <(debconf-show johomu 2>/dev/null) && fail "debconf answers survived purge"
# postinst creates the venv's python3.X symlinks itself, so dpkg does not own them
# and will not remove them - without postrm's cleanup /opt/johomu survives a
# purge as a directory of dangling symlinks.
[ ! -e /opt/johomu ] || fail "/opt/johomu survived purge: $(ls -R /opt/johomu | head -5)"
# The rsyslog/logrotate config files themselves are real conffiles, removed by
# dpkg's own purge handling; the dedicated logfile and any rotated/compressed
# backups are runtime-created (by rsyslog, not the package) and need postrm's
# own explicit cleanup.
[ ! -e /etc/rsyslog.d/49-johomu.conf ] || fail "rsyslog conffile survived purge"
[ ! -e /etc/logrotate.d/johomu ] || fail "logrotate conffile survived purge"
ls /var/log/johomu.log* >/dev/null 2>&1 && fail "log file/backups survived purge"
pass "purge: config, credentials, drop-in, user, debconf answers, and log files all removed"

# --- Scenario: nothing configured stops the service and is not respawned ----
# A fully-defaulted install (no debconf answers seeded, and the purge above ran
# postrm's db_purge, so every question is back to its blank template default):
# sources-to-configure selects nothing, so postinst auto-enables nothing and the
# shipped example's bare `sources:` key (every entry commented out, parses as null)
# stands. The service must log that plainly and exit rather than start a phantom
# Hue worker (the pre-fix behaviour this whole story exists to remove) - and, since
# that exit shares ConfigError's code 1, systemd must not respawn it either
# (RestartPreventExitStatus=1 in the unit). It must still report Active: failed,
# not a clean inactive/dead - RestartPreventExitStatus alone doesn't make an exit
# code "successful" (that's SuccessExitStatus=, deliberately not set here), and an
# admin/monitoring tool alerting on `systemctl is-failed` should still be told this
# needs attention.
echo "=== scenario: nothing configured stops the service and is not respawned ==="
if [ "$HAVE_SYSTEMD" = 1 ]; then
    dpkg -i "$DEB" >/dev/null 2>&1 || dpkg -i "$DEB"
    grep -qE '^sources:\s*$' "$COLLECTORS" || fail "expected a bare 'sources:' on a fully-defaulted install, got: $(grep '^sources:' "$COLLECTORS")"
    systemctl enable --now johomu >/dev/null 2>&1
    sleep 8  # past RestartSec (5s) - a bounce would already have happened by now
    systemctl is-active --quiet johomu \
        && fail "service is still active with nothing configured - should have exited"
    systemctl is-failed --quiet johomu \
        || fail "service should report as failed (not just inactive) so monitoring notices - got: $(systemctl is-active johomu)"
    restarts_1=$(systemctl show -p NRestarts --value johomu)
    sleep 8
    restarts_2=$(systemctl show -p NRestarts --value johomu)
    [ "$restarts_1" = "$restarts_2" ] \
        || fail "service was respawned ($restarts_1 -> $restarts_2 restarts) - RestartPreventExitStatus=1 did not take effect"
    grep -q "No sources are configured" < <(journalctl -u johomu --no-pager 2>/dev/null) \
        || fail "expected the 'no sources are configured' message in the journal"
    pass "nothing configured: service logs plainly, stops, reports failed, and is not respawned by systemd"
    dpkg -P johomu >/dev/null 2>&1 || dpkg -P johomu
else
    echo "note: skipping nothing-configured scenario (systemd not running here)"
fi

echo "ALL PACKAGING SCENARIOS PASSED"
