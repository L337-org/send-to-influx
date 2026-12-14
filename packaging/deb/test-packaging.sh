#!/bin/bash
# Scenario tests for the .deb's debconf/maintainer-script behaviour.
#
# Exercises the full install lifecycle against a built package: upgrade from
# the latest published release, fresh seeded install, upgrade silence,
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
#   HUE_TEST_SECRET       secret used for the seeded Hue credential
#                         (defaults to a random value; CI passes a masked one)
#   SKIP_RELEASE_UPGRADE  set to 1 to skip the released-package upgrade
#                         scenario (e.g. no network)
set -euo pipefail

DEB="${1:?usage: test-packaging.sh <path-to-built.deb>}"
DEB="$(cd "$(dirname "$DEB")" && pwd)/$(basename "$DEB")"
SETTINGS=/etc/send-to-influx/settings.yaml
CREDSTORE=/etc/send-to-influx/credstore.encrypted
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
        systemctl show -p ActiveState,SubState,MainPID,NRestarts,ExecMainStatus,Result send-to-influx 2>&1 || true
        echo "--- diagnostics: last upgrade output"
        echo "${LAST_UPGRADE_OUTPUT:-(none captured)}"
        echo "--- diagnostics: journal since $SERVICE_DIAG_SINCE"
        journalctl -u send-to-influx --since "$SERVICE_DIAG_SINCE" --no-pager 2>&1 || true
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
            rm -rf "$dir"
            return 1
        fi
    done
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
trap 'kill "$FAKE_INFLUX_PID" 2>/dev/null || true' EXIT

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

# Hue-only seeding - used against the *released* package, whose templates
# predate the nuki choice and the mqtt-* questions: preseeding answers for
# templates the old package doesn't ship (or a multiselect value outside its
# Choices) is undefined-behaviour territory, so the release-upgrade scenario
# sticks to what that package understands.
#
# influx-identity/influx-secret point at the same local stub HTTP server the
# "fresh seeded install" scenario uses (FAKE_INFLUX_PORT), not left blank:
# postinst only ever adds a source to sources: when INFLUX_OK=1, which
# requires either a resolved identity+secret pair or an already-stored
# InfluxDB credential - blank fields (the previous state here) mean hue is
# never actually auto-enabled anywhere in this scenario, so sources: stays
# empty throughout the whole release-upgrade flow below. That was invisible
# while default_source made an empty sources: still pass --check-config;
# since default_source was retired, "no sources are configured" is a hard
# --check-config failure, and the later post-upgrade-reconfigure step in this
# same scenario asserts --check-config still passes. Seeding a real (fake but
# reachable) credential here lets hue auto-enable now and migrates an
# influx-user/influx-password credential into systemd-creds, which is what
# lets the later reconfigure step (which never re-supplies influx-identity/
# influx-secret) auto-enable nuki too via the stored-credential fallback.
seed_answers() {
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
send-to-influx send-to-influx/sources-to-configure multiselect hue, nuki
send-to-influx send-to-influx/mqtt-broker-host string ci-mqtt-broker.example.com
send-to-influx send-to-influx/mqtt-username string ci-mqtt-reader
send-to-influx send-to-influx/mqtt-password password ${MQTT_TEST_SECRET}
send-to-influx send-to-influx/mcp-enable boolean true
send-to-influx send-to-influx/mcp-public-url string https://ci-mcp.example.org
send-to-influx send-to-influx/mcp-user string ci-mcp-user
send-to-influx send-to-influx/mcp-password password ${MCP_TEST_SECRET}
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
    grep -q "send-to-influx upgraded" <<<"$out" || { echo "$out"; fail "$1: upgrade message missing"; }
    LAST_UPGRADE_OUTPUT="$out"
}

# --- Scenario: upgrade over the latest published release ---------------------
# The released package is the conffile / db_unregister era - this proves the
# transition (obsolete-conffile handover, no re-prompt for the unregistered
# secret, config/credentials preserved) rather than only new->new upgrades.
if [ "${SKIP_RELEASE_UPGRADE:-0}" = 1 ]; then
    echo "note: skipping release-upgrade scenario (SKIP_RELEASE_UPGRADE=1)"
else
    OLD_DEB=""
    auth=()
    [ -n "${GITHUB_TOKEN:-}" ] && auth=(-H "Authorization: Bearer $GITHUB_TOKEN")
    old_url=$(curl -fsSL "${auth[@]}" https://api.github.com/repos/L337-org/johomu/releases/latest 2>/dev/null \
        | grep -o 'https://[^"]*_all\.deb' | head -1) || true
    # No auth on the asset download: the token is only needed for API rate
    # limits, and the download redirects cross-host (older curl would forward
    # the Authorization header there, which the object store rejects).
    if [ -n "$old_url" ] && curl -fsSL -o /tmp/released.deb "$old_url"; then
        OLD_DEB=/tmp/released.deb
    fi
    if [ -z "$OLD_DEB" ]; then
        echo "note: skipping release-upgrade scenario (could not download the latest release .deb)"
    else
        echo "=== scenario: upgrade over the latest published release ($(dpkg-deb -f "$OLD_DEB" Version)) ==="
        seed_answers
        dpkg -i "$OLD_DEB" >/dev/null 2>&1 || dpkg -i "$OLD_DEB"
        sed -i 's/ci-test-bridge.example.com/hand-edited.example.com/' "$SETTINGS"
        sum_before=$(md5sum < "$SETTINGS")
        upgrade_and_assert_silent "release upgrade"
        [ "$(md5sum < "$SETTINGS")" = "$sum_before" ] || fail "release upgrade modified settings.yaml"
        # The venv's per-minor symlinks are created by postinst rather than shipped,
        # specifically so dpkg's cleanup of the previous version cannot resolve old
        # lib/python3.<minor>/... paths through them into the newly-unpacked tree -
        # which produced ~166 "unable to delete old directory" warnings on a release
        # upgrade. Assert both halves: the warnings are gone AND the symlinks that
        # make the venv usable on any supported interpreter are actually there.
        grep -q "unable to delete old directory" <<<"$LAST_UPGRADE_OUTPUT" \
            && { grep -c "unable to delete" <<<"$LAST_UPGRADE_OUTPUT"; fail "release upgrade printed stale-directory warnings"; }
        [ -d /opt/send-to-influx/venv/lib/python3 ] || fail "venv site-packages not at the version-independent path"
        # The floor, read from the package's own Depends: so raising it needs no edit here,
        # a minor in between, and the ceiling - and the minor below the floor must be gone,
        # since preinst's venv deletion is what clears a link the old release made.
        floor=$(dpkg-deb -f "$DEB" Depends | sed -n 's/.*python3 (>= 3\.\([0-9]*\)).*/\1/p')
        [ -n "$floor" ] || fail "could not read the python3 floor from the package's Depends:"
        for m in "$floor" $((floor + 1)) 30; do
            [ "$(readlink "/opt/send-to-influx/venv/lib/python3.$m")" = python3 ] \
                || fail "venv lib/python3.$m is not a symlink to python3"
        done
        [ ! -e "/opt/send-to-influx/venv/lib/python3.$((floor - 1))" ] && [ ! -L "/opt/send-to-influx/venv/lib/python3.$((floor - 1))" ] \
            || fail "venv lib/python3.$((floor - 1)), below the python3 floor, survived the upgrade"
        if [ "$CREDS_WORK" = 1 ]; then
            [ -e "$CREDSTORE/hue-user.cred" ] || fail "stored credential lost across release upgrade"
        fi
        pass "release upgrade: silent, settings.yaml and credential preserved"

        # Simulate an install that predates the mqtt:/nuki: sections, regardless of
        # whether the currently-published "latest release" happens to already ship
        # them - it does as of 4.4, which made this scenario fail outright the
        # moment 4.4 became latest, since its own example_settings.yaml (copied
        # verbatim into settings.yaml on install) already has both sections
        # unconditionally. Relying on the real gap between "latest release" and
        # current dev content only works until a section they both already have
        # stops being new, so strip them here instead of asserting their absence.
        # Reconfiguring and selecting nuki must then back-fill both from the
        # shipped example - otherwise --set-field fails ("no 'mqtt:' section
        # found") and, worse, enabling the source writes it into sources: with no
        # nuki: block behind it, which makes load_settings() raise a fatal
        # ConfigError and stops the WHOLE service, taking every already-working
        # source down with it. Both were live bugs.
        # set -e does not trigger on a failing left side of && (it's exempt as
        # part of an and-or list), so a broken awk here would silently fall
        # through to mv never running - fail each step explicitly instead of
        # relying only on the content checks below to notice.
        awk '
            skip && /^[^ \t]/ { skip = 0 }
            /^mqtt:/ || /^nuki:/ { skip = 1; next }
            skip { next }
            { print }
        ' "$SETTINGS" > "$SETTINGS.tmp" || fail "test setup: awk failed to strip the mqtt:/nuki: sections"
        mv "$SETTINGS.tmp" "$SETTINGS" || fail "test setup: failed to replace settings.yaml with the stripped copy"
        grep -q "^mqtt:" "$SETTINGS" && fail "test setup: failed to strip the mqtt: section for the backfill scenario"
        grep -q "^nuki:" "$SETTINGS" && fail "test setup: failed to strip the nuki: section for the backfill scenario"
        debconf-set-selections <<EOF
send-to-influx send-to-influx/sources-to-configure multiselect nuki
send-to-influx send-to-influx/mqtt-broker-host string ci-mqtt-broker.example.com
send-to-influx send-to-influx/mqtt-username string ci-mqtt-reader
send-to-influx send-to-influx/mqtt-password password ${MQTT_TEST_SECRET}
EOF
        out=$(dpkg-reconfigure -fnoninteractive send-to-influx 2>&1) || { echo "$out"; fail "post-upgrade reconfigure failed"; }
        grep -q "^mqtt:" "$SETTINGS" || { echo "$out"; fail "mqtt: section not back-filled after upgrade"; }
        grep -q "^nuki:" "$SETTINGS" || { echo "$out"; fail "nuki: section not back-filled after upgrade"; }
        grep -q "ci-mqtt-broker.example.com" "$SETTINGS" || fail "mqtt.broker_host not written after back-fill"
        # dpkg-reconfigure runs preinst as "upgrade <version>" with no unpack
        # following it, so anything preinst deletes is gone for good - an earlier
        # version of it removed the whole venv here and permanently broke the install.
        [ -x /usr/sbin/send-to-influx-set-credential ] || fail "reconfigure destroyed the venv"
        creds_dir="$(credentials_directory_for_check)" || fail "could not decrypt the credstore for the post-upgrade check-config"
        check_status=0
        CREDENTIALS_DIRECTORY="$creds_dir" \
            /opt/send-to-influx/venv/bin/send-to-influx --settings "$SETTINGS" --check-config >/dev/null \
            || check_status=$?
        rm -rf "$creds_dir"
        [ "$check_status" -eq 0 ] || fail "settings.yaml no longer valid after post-upgrade reconfigure"
        pass "post-upgrade reconfigure: sections back-filled, venv intact, config still valid"

        # The OAuth state migration must refuse a symlink rather than follow it. postinst runs
        # as root, and the installs the migration exists for are precisely those where
        # /etc/send-to-influx was writable by the service user - so a planted symlink is
        # reachable. `[ -f ]` is true for a symlink to a regular file, `mv` moves the link
        # rather than its target, and `chown` dereferences by default: the sequence would have
        # handed ownership of any root-owned file to the service user during an upgrade.
        printf 'do not chown me\n' > /root/state-symlink-canary
        chown root:root /root/state-symlink-canary
        chmod 600 /root/state-symlink-canary
        rm -f /etc/send-to-influx/mcp-oauth-state.json
        ln -s /root/state-symlink-canary /etc/send-to-influx/mcp-oauth-state.json
        # The exit status is checked, not discarded. An untouched canary proves nothing if
        # dpkg-reconfigure never ran - the assertions below would pass for the wrong reason,
        # which is exactly the shape of guard this suite exists to avoid. The refusal is a
        # message on stderr, not a failure, so postinst must still succeed here; if refusing a
        # symlink ever becomes fatal, that is itself worth failing on.
        reconf_out="$(DEBCONF_FRONTEND=noninteractive dpkg-reconfigure -f noninteractive send-to-influx 2>&1)" \
            || fail "dpkg-reconfigure failed with a symlinked state file, so the migration guard was never exercised: $reconf_out"
        # Reported, not asserted. Whether debconf's noninteractive frontend passes maintainer-
        # script stderr through is not something this suite can rely on, and failing the run on
        # a missing message would be failing on the harness rather than on the property. The
        # canary assertions below are the substantive check; the exit status above proves the
        # code ran at all.
        if grep -q "refusing to migrate it" <<<"$reconf_out"; then
            echo "  (postinst reported refusing the symlink, as intended)" >&2
        else
            echo "  (note: postinst's refusal message was not visible in dpkg-reconfigure output)" >&2
        fi
        canary_owner="$(stat -c %U /root/state-symlink-canary)"
        canary_mode="$(stat -c %a /root/state-symlink-canary)"
        [ "$canary_owner" = "root" ] \
            || fail "the state migration followed a symlink and chowned /root/state-symlink-canary to $canary_owner"
        [ "$canary_mode" = "600" ] \
            || fail "the state migration followed a symlink and chmodded /root/state-symlink-canary to $canary_mode"
        [ ! -e /var/lib/send-to-influx/mcp-oauth-state.json ] \
            || fail "the state migration moved a symlink into the state directory"
        rm -f /etc/send-to-influx/mcp-oauth-state.json /root/state-symlink-canary
        pass "the OAuth state migration refuses a symlink instead of dereferencing it"

        dpkg -P send-to-influx >/dev/null 2>&1
        pass "released-then-upgraded install purged cleanly"
    fi
fi

# --- Scenario: fresh seeded install ------------------------------------------
echo "=== scenario: fresh seeded install ==="
seed_answers_nuki
dpkg -i "$DEB" >/dev/null 2>&1 || dpkg -i "$DEB"
/opt/send-to-influx/venv/bin/send-to-influx --version >/dev/null || fail "--version smoke test failed"
# Each entry point is installed under its johomu name and its earlier name, and the command
# line reports the package's version under both.
# A dev build spells its suffix differently on each side (8.0.0~dev... for dpkg, 8.0.0.dev... for
# Python), so the release both start with is what is compared.
deb_version=$(dpkg-query -W -f='${Version}' send-to-influx)
release=${deb_version%%~*}
for command in johomu send-to-influx; do
    reported=$(/opt/send-to-influx/venv/bin/$command --version) || fail "$command --version failed"
    case "${reported##* }" in
        "$release" | "$release".dev*) ;;
        *) fail "$command --version reported '$reported', the package is $deb_version" ;;
    esac
done
for command in johomu-set-credential send-to-influx-set-credential; do
    [ -x "/opt/send-to-influx/venv/bin/$command" ] || fail "$command is not installed in the venv"
done
cp /usr/share/send-to-influx/example_settings.yaml /tmp/ci-settings.yaml
# The shipped example ships nothing enabled (a bare `sources:` key with every entry
# commented out, so it parses as null) by design, so --check-config must report that
# as a failure rather than "Configuration OK".
/opt/send-to-influx/venv/bin/send-to-influx --check-config --settings /tmp/ci-settings.yaml >/dev/null \
    && fail "--check-config unexpectedly succeeded on the shipped example (nothing is configured)"
# Captured rather than piped directly into grep: under this script's `set -o pipefail`, a
# pipeline reports failure if send-to-influx exits non-zero (which it does here, by
# design) regardless of whether grep found the message - see the stream_out/stream_err
# capture pattern used just below for the same reason.
nothing_configured_err=$(/opt/send-to-influx/venv/bin/send-to-influx --check-config --settings /tmp/ci-settings.yaml 2>&1 >/dev/null || true)
grep -qi "no sources are configured" <<<"$nothing_configured_err" \
    || fail "expected the no-sources-configured message on the shipped example, got: $nothing_configured_err"
# A copy with one source enabled - the shipped hue: block's interval/db and the shipped
# influx: block's url/user/password already satisfy validate_settings() on their own
# (their values being placeholders isn't checked there, only presence), so enabling
# "hue" is the only change needed to get a clean "Configuration OK" - used below to
# prove the verdict lands on stdout.
cp /tmp/ci-settings.yaml /tmp/ci-good-settings.yaml
sed -i 's/^sources:$/sources: ["hue"]/' /tmp/ci-good-settings.yaml
grep -q 'sources: \["hue"\]' /tmp/ci-good-settings.yaml || fail "test setup: failed to enable hue in ci-good-settings.yaml"
# Which stream carries diagnostics, asserted against the *installed* artefact rather than a
# checkout. Deliberately not done via the journal: systemd captures stdout and stderr alike, so
# a line appearing in journalctl proves it was captured, never which fd it came from. Running
# the binary directly is what distinguishes them. An invalid config is the cheapest trigger -
# it must report on stderr and leave stdout empty, since stdout is where --dump/--print put
# JSON a caller has to parse.
printf 'sources: [hue]\ninflux: {db: home, user: u, password: p}\nhue: {host: h, user: t, interval: 5, db: home}\n' \
    > /tmp/ci-bad-settings.yaml
chmod 600 /tmp/ci-bad-settings.yaml
stream_out=$(/opt/send-to-influx/venv/bin/send-to-influx --check-config --settings /tmp/ci-bad-settings.yaml 2>/dev/null || true)
stream_err=$(/opt/send-to-influx/venv/bin/send-to-influx --check-config --settings /tmp/ci-bad-settings.yaml 2>&1 >/dev/null || true)
[ -z "$stream_out" ] || fail "diagnostics reached stdout on the installed package: $stream_out"
grep -q "Configuration error" <<<"$stream_err" || fail "diagnostics did not reach stderr on the installed package"
good_out=$(/opt/send-to-influx/venv/bin/send-to-influx --check-config --settings /tmp/ci-good-settings.yaml 2>/dev/null) \
    || fail "--check-config failed on a valid config on the installed package"
grep -q "Configuration OK" <<<"$good_out" || fail "the --check-config verdict is not on stdout on the installed package"
rm -f /tmp/ci-bad-settings.yaml /tmp/ci-good-settings.yaml
pass "installed package: diagnostics on stderr, the --check-config verdict on stdout"
[ -f "$SETTINGS" ] || fail "settings.yaml not created"
[ -f /usr/share/send-to-influx/example_settings.yaml ] || fail "example not shipped under /usr/share"
# The Nuki migration and its instructions ship beside the example, so an apt install can run
# the 5.2->5.3 data migration without cloning the repo. Asserted because the alternative
# failure is silent: the collector works fine, and the operator only discovers the script is
# missing at the point they need to rescue their history.
[ -f /usr/share/send-to-influx/migrate-nuki-device-tag.py ] \
    || fail "the Nuki migration script is not shipped under /usr/share"
[ -x /usr/share/send-to-influx/migrate-nuki-device-tag.py ] \
    || fail "the Nuki migration script is not executable"
[ -f /usr/share/send-to-influx/UPGRADING.md ] || fail "UPGRADING.md is not shipped under /usr/share"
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
/opt/send-to-influx/venv/bin/python3 /usr/share/send-to-influx/migrate-nuki-device-tag.py --help \
    >/dev/null 2>&1 || fail "the Nuki migration script does not run under the packaged venv python"
pass "the Nuki migration script and UPGRADING.md ship under /usr/share, off \$PATH, runnable"
# settings.yaml is deliberately NOT a conffile (see build-deb.sh) - but the
# rsyslog/logrotate config deliberately IS, since no maintainer script
# ever rewrites either. Assert exactly those two, no more, no fewer.
CONFFILES_ACTUAL="$(dpkg-deb -I "$DEB" conffiles 2>/dev/null | tr -d ' ' | sort)"
CONFFILES_EXPECTED="$(printf '%s\n' /etc/logrotate.d/send-to-influx /etc/rsyslog.d/49-send-to-influx.conf | sort)"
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
INSTALLED_FILES="$(dpkg -L send-to-influx)"
# A here-string, not a pipe from echo - grep reads it as a temp file/fd, with
# no live producer process on the other end that an early match could SIGPIPE.
grep -qx /etc/rsyslog.d/49-send-to-influx.conf <<< "$INSTALLED_FILES" || fail "rsyslog config not shipped"
grep -qx /etc/logrotate.d/send-to-influx <<< "$INSTALLED_FILES" || fail "logrotate config not shipped"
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
    touch /var/log/send-to-influx.log
    logrotate -d -f /etc/logrotate.d/send-to-influx >/tmp/logrotate-check.out 2>&1 || true
    rm -f /var/log/send-to-influx.log
    # Anchored on the actual "error:" prefix logrotate uses for a genuine
    # parse/permission failure (verified directly), not a bare substring -
    # a success run could otherwise false-positive on unrelated text
    # containing "error" (e.g. a future version's own summary line).
    grep -q "^error:" /tmp/logrotate-check.out && fail "shipped logrotate config fails to parse: $(cat /tmp/logrotate-check.out)"
else
    echo "logrotate not installed - skipping logrotate config validation"
fi
[ "$(stat -c '%U:%G %a' "$SETTINGS")" = "send-to-influx:send-to-influx 644" ] || fail "settings.yaml owner/mode wrong"
[ "$(stat -c '%U' /opt/send-to-influx)" = root ] || fail "/opt/send-to-influx not root-owned"
# abi3 extensions (cryptography, via the mcp SDK's pyjwt[crypto]) ship one wheel
# per architecture whose .so name carries no architecture tag, so build-deb.sh
# stages both as <name>.so.<arch> and postinst links the host's own. Assert the
# whole chain, because every link in it fails silently: both variants present in
# the package, the link created, pointing at THIS host's architecture, and - the
# one that actually matters - the module importable by the venv's interpreter.
SP=/opt/send-to-influx/venv/lib/python3/site-packages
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
    /opt/send-to-influx/venv/bin/python3 -c "import cryptography.exceptions" \
        || fail "cryptography not importable from the installed venv"
    # The real point of all of it: the mcp SDK imports cryptography unconditionally,
    # so this is what would have failed at service start.
    /opt/send-to-influx/venv/bin/python3 -c "import mcp.server.mcpserver" \
        || fail "mcp SDK not importable from the installed venv"
    # cffi is per-minor rather than abi3, and only the running interpreter's variant
    # can be proven here - the build fails if any of the matrix is missing.
    /opt/send-to-influx/venv/bin/python3 -c "import _cffi_backend" \
        || fail "_cffi_backend not importable from the installed venv"
    pass "abi3/compiled extensions: both variants shipped, correct one linked, mcp SDK imports"
else
    echo "architecture $(dpkg --print-architecture) has no staged abi3 variant - skipping"
fi
/opt/send-to-influx/venv/bin/python3 - <<PYEOF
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
    /opt/send-to-influx/venv/bin/python3 - <<PYEOF || fail "MCP block not applied when systemd-creds works"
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
    /opt/send-to-influx/venv/bin/python3 - <<PYEOF || fail "MCP not cleanly disabled when systemd-creds is unavailable"
import yaml
d = yaml.safe_load(open("$SETTINGS", encoding="utf8"))
assert not d.get("mcp", {}).get("user"), "mcp.user should be reverted when mcp-password can't be stored"
PYEOF
    /opt/send-to-influx/venv/bin/send-to-influx --check-config --settings "$SETTINGS" >/dev/null 2>&1 \
        || fail "settings.yaml invalid after MCP disabled-on-no-creds"
fi
# The seeded MCP secret must not leak into settings.yaml or debconf's database.
# -F (literal) and -- (end of options), like the assert_secret_absent helper: the
# secret is arbitrary text, so it must never be treated as a regex or a flag.
grep -qF -- "$MCP_TEST_SECRET" "$SETTINGS" && fail "MCP password leaked into settings.yaml"
grep -rqF -- "$MCP_TEST_SECRET" /var/cache/debconf/ && fail "MCP password left in debconf database"
assert_secret_absent "$SETTINGS"
assert_secret_absent /var/cache/debconf/
pass "fresh install: fields applied (incl. shared mqtt + mcp blocks), credentials migrated, secrets cleared everywhere"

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
    systemctl enable --now send-to-influx >/dev/null 2>&1
    sleep 3
    systemctl is-active --quiet send-to-influx || fail "service did not stay active on the seeded config"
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
        # the service runs as send-to-influx while /etc/send-to-influx is root-owned 755, so
        # the OAuth state file - and the .tmp its atomic write needs beside it - could never
        # be created. save() logs the failure and carries on by design, so nothing crashed
        # and nothing failed a test; the only symptom was a connected MCP client having to
        # re-authorize after every restart, which an operator meets at upgrades.
        #
        # So assert the directory the service can actually write, with the ownership and mode
        # systemd's StateDirectory= is supposed to give it. The file itself only appears once
        # a client registers, which this suite has no client to do - the writability of the
        # directory is the property that was missing, and it is what the unit now provides.
        STATE_DIR=/var/lib/send-to-influx
        [ -d "$STATE_DIR" ] || fail "systemd did not create $STATE_DIR from StateDirectory="
        [ "$(stat -c %U "$STATE_DIR")" = "send-to-influx" ] \
            || fail "$STATE_DIR is owned by $(stat -c %U "$STATE_DIR"), not the service user"
        [ "$(stat -c %a "$STATE_DIR")" = "700" ] \
            || fail "$STATE_DIR is mode $(stat -c %a "$STATE_DIR"), expected 700 - it holds tokens"
        # The check that would have caught the bug: can the service user actually create a
        # file there? Tested as the service user, not as root, since root could write either
        # way. Skipped rather than failed where neither runuser nor su is available - the
        # ownership and mode assertions above already cover it, and a guard that fails for a
        # missing tool is one someone switches off.
        if command -v runuser >/dev/null 2>&1; then
            as_service_user() { runuser -u send-to-influx -- "$@"; }
        elif command -v su >/dev/null 2>&1; then
            as_service_user() { su -s /bin/sh send-to-influx -c "$*"; }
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
        [ "$(stat -c %U /etc/send-to-influx)" = "root" ] \
            || fail "/etc/send-to-influx is no longer root-owned - the state file should have moved, not /etc opened up"
        pass "/etc/send-to-influx stayed root-owned"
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
        service_journal="$(journalctl -u send-to-influx --no-pager 2>/dev/null || true)"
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
        systemctl restart send-to-influx >/dev/null 2>&1 || true
        log_ok=0
        for _ in $(seq 1 15); do
            if grep -q "Starting johomu" /var/log/send-to-influx.log 2>/dev/null; then
                log_ok=1; break
            fi
            sleep 1
        done
        if [ "$log_ok" = 1 ]; then
            pass "rsyslog routes the service's logging to /var/log/send-to-influx.log"
        else
            # Every line guarded: this block only runs when something is already wrong, and under
            # `set -euo pipefail` an unguarded `grep -c` on an empty file or `grep -o` with no match
            # exits 1 and takes the run down mid-dump - which previously stopped the output before
            # the useful part.
            echo "  logfile: $(ls -l /var/log/send-to-influx.log 2>&1 || true)"
            echo "  logfile lines: $(wc -l < /var/log/send-to-influx.log 2>/dev/null || echo 0)"
            journal_json="$(journalctl -u send-to-influx -o json --no-pager -n 1 2>/dev/null || true)"
            echo "  identifier: $(grep -o '"SYSLOG_IDENTIFIER":"[^"]*"' <<< "$journal_json" | head -1 || true)"
            # Count OUR lines specifically - syslog renders them as "send-to-influx[pid]:" - not any
            # line merely mentioning the string, which also matches systemd's own unit messages and
            # made an earlier version of this dump misleading.
            echo "  our lines in syslog: $(grep -c 'send-to-influx\[' /var/log/syslog 2>/dev/null || echo 0)"
            echo "  any mention in syslog: $(grep -c 'send-to-influx' /var/log/syslog 2>/dev/null || echo 0)"
            echo "  rsyslog loaded our rule: $(pgrep -x rsyslogd >/dev/null 2>&1 && echo 'rsyslogd running' || echo 'rsyslogd absent')"
            fail "/var/log/send-to-influx.log captured no startup line although journald->syslog forwarding was proven working"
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
        if systemctl is-active --quiet send-to-influx; then
            active_ok=1; break
        fi
        sleep 1
    done
    [ "$active_ok" = 1 ] || fail "service did not reach 'active' before the restart-on-upgrade scenario (state: $(systemctl is-active send-to-influx 2>&1 || true))"
    pid_before=$(systemctl show -p MainPID --value send-to-influx)
    SERVICE_DIAG_SINCE="$(date '+%Y-%m-%d %H:%M:%S')"
    upgrade_and_assert_silent "upgrade with running service"
    grep -q "has been restarted" <<<"$LAST_UPGRADE_OUTPUT" || fail "expected the restarted upgrade message"
    systemctl is-active --quiet send-to-influx || fail "service not active after restart-on-upgrade"
    pid_after=$(systemctl show -p MainPID --value send-to-influx)
    [ "$pid_before" != "$pid_after" ] || fail "MainPID unchanged - service was not actually restarted"
    # preinst stops the service before removing the venv and leaves a marker for postinst;
    # one left behind would make a later configure start a service the operator stopped.
    [ ! -e /run/send-to-influx.restart-after-upgrade ] || fail "preinst's restart marker was left behind after the upgrade"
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
if [ "\$*" = "-rf /opt/send-to-influx/venv" ]; then
    systemctl is-active send-to-influx > "$ctrl/state-at-rm" 2>&1 || true
fi
exec "$(command -v rm)" "\$@"
SHIM
    chmod 755 "$ctrl/shim/rm"
    for from in active activating; do
        SERVICE_DIAG_SINCE="$(date '+%Y-%m-%d %H:%M:%S')"
        systemctl is-active --quiet send-to-influx || fail "service not active before the preinst check ($from)"
        if [ "$from" = activating ]; then
            systemctl kill -s KILL send-to-influx
            for _ in $(seq 1 20); do
                [ "$(systemctl is-active send-to-influx 2>&1 || true)" = activating ] && break
                sleep 0.1
            done
            state="$(systemctl is-active send-to-influx 2>&1 || true)"
            [ "$state" = activating ] || fail "could not put the unit in its restart wait (state '$state')"
        fi
        rm -f "$ctrl/state-at-rm"
        preinst_out="$(PATH="$ctrl/shim:$PATH" sh "$ctrl/control/preinst" upgrade "$(dpkg-deb -f "$DEB" Version)" 2>&1)" \
            || { echo "$preinst_out"; fail "preinst upgrade failed ($from)"; }
        [ -e "$ctrl/state-at-rm" ] || fail "preinst did not remove the venv through rm -rf as the shim expects ($from)"
        state="$(cat "$ctrl/state-at-rm")"
        [ "$state" = inactive ] || fail "preinst removed the venv with the service '$state', starting from '$from' - it must stop it first"
        [ -e /run/send-to-influx.restart-after-upgrade ] || fail "preinst stopped the service but left no marker for postinst ($from)"
        upgrade_and_assert_silent "upgrade after preinst stopped the service ($from)"
        grep -q "has been restarted" <<<"$LAST_UPGRADE_OUTPUT" || fail "expected the restarted upgrade message after preinst stopped the service ($from)"
        systemctl is-active --quiet send-to-influx || fail "service not started again after preinst stopped it ($from)"
        [ ! -e /run/send-to-influx.restart-after-upgrade ] || fail "postinst left the restart marker behind ($from)"
        SERVICE_DIAG_SINCE=""
        pass "preinst stops the service before removing the venv, from '$from', and postinst starts it again"
        # Settle before the next round, as above, so its kill lands on a running process.
        for _ in $(seq 1 15); do systemctl is-active --quiet send-to-influx && break; sleep 1; done
        sleep 2
    done
    rm -rf "$ctrl"
else
    echo "note: skipping restart-on-upgrade scenario (systemd not running here)"
fi

# --- Scenario: reconfigure applies answers; stored creds satisfy blank secrets
echo "=== scenario: dpkg-reconfigure ==="
out=$(dpkg-reconfigure -fnoninteractive send-to-influx 2>&1) || { echo "$out"; fail "reconfigure failed"; }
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
    printf 'ci-test-influx-token' | /usr/sbin/send-to-influx-set-credential influx-token >/dev/null
    debconf-set-selections <<'EOF'
send-to-influx send-to-influx/influx-url string http://influx-changed.example.com:8086
EOF
    out=$(dpkg-reconfigure -fnoninteractive send-to-influx 2>&1) || { echo "$out"; fail "reconfigure with stored token failed"; }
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
send-to-influx send-to-influx/influx-secret password ci-rotated-token
EOF
    out=$(dpkg-reconfigure -fnoninteractive send-to-influx 2>&1) || { echo "$out"; fail "token-rotation reconfigure failed"; }
    [ "$(md5sum < "$CREDSTORE/influx-token.cred")" != "$sum_cred" ] || fail "secret entered with blank identity did not rotate the stored token"
    pass "reconfigure: a new secret alone rotates the stored influx-token"
fi

# --- Scenario: per-source questions are visible at debconf's default priority
echo "=== scenario: question visibility at priority high ==="
# teletype frontend at priority high (debconf's default threshold): blank the
# three InfluxDB prompts, pick "1" (hue) at the multiselect, blank the rest.
out=$(on_teletype $'\n\n\n1\n\n\n\n\n\n' dpkg-reconfigure -p high send-to-influx) || true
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
out=$(on_teletype $'\n\n\n9\n\n\n\n\n\n' dpkg-reconfigure -p high send-to-influx) || true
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
    /usr/sbin/send-to-influx-set-credential mqtt-password --remove >/dev/null
fi
debconf-set-selections <<'EOF'
send-to-influx send-to-influx/sources-to-configure multiselect nuki
send-to-influx send-to-influx/mqtt-broker-host string ci-mqtt-broker.example.com
send-to-influx send-to-influx/mqtt-username string ci-mqtt-reader
send-to-influx send-to-influx/mqtt-password password
EOF
out=$(dpkg-reconfigure -fnoninteractive send-to-influx 2>&1) || { echo "$out"; fail "incoherent-auth reconfigure failed"; }
grep -qi "username given without a password" <<<"$out" \
    || { echo "$out"; fail "expected the incoherent-auth warning instead of auto-enabling"; }
pass "incoherent MQTT auth warns instead of auto-enabling"

# --- Scenario: purge -----------------------------------------------------------
echo "=== scenario: purge ==="
dpkg -P send-to-influx >/dev/null 2>&1 || dpkg -P send-to-influx
[ ! -e /etc/send-to-influx ] || fail "/etc/send-to-influx survived purge"
# systemd removes a StateDirectory only on `systemctl clean`, never on package removal, so
# postrm has to take it - it holds OAuth client registrations and hashed refresh tokens, which
# must not outlive the package.
[ ! -e /var/lib/send-to-influx ] || fail "/var/lib/send-to-influx survived purge (OAuth state)"
[ ! -e /etc/systemd/system/send-to-influx.service.d ] || fail "systemd drop-in directory survived purge"
getent passwd send-to-influx >/dev/null 2>&1 && fail "service user survived purge"
if [ "$HAVE_SYSTEMD" = 1 ]; then
    systemctl is-active --quiet send-to-influx 2>/dev/null && fail "service still active after purge"
fi
grep -q . < <(debconf-show send-to-influx 2>/dev/null) && fail "debconf answers survived purge"
# postinst creates the venv's python3.X symlinks itself, so dpkg does not own them
# and will not remove them - without postrm's cleanup /opt/send-to-influx survives a
# purge as a directory of dangling symlinks.
[ ! -e /opt/send-to-influx ] || fail "/opt/send-to-influx survived purge: $(ls -R /opt/send-to-influx | head -5)"
# The rsyslog/logrotate config files themselves are real conffiles, removed by
# dpkg's own purge handling; the dedicated logfile and any rotated/compressed
# backups are runtime-created (by rsyslog, not the package) and need postrm's
# own explicit cleanup.
[ ! -e /etc/rsyslog.d/49-send-to-influx.conf ] || fail "rsyslog conffile survived purge"
[ ! -e /etc/logrotate.d/send-to-influx ] || fail "logrotate conffile survived purge"
ls /var/log/send-to-influx.log* >/dev/null 2>&1 && fail "log file/backups survived purge"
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
    grep -qE '^sources:\s*$' "$SETTINGS" || fail "expected a bare 'sources:' on a fully-defaulted install, got: $(grep '^sources:' "$SETTINGS")"
    systemctl enable --now send-to-influx >/dev/null 2>&1
    sleep 8  # past RestartSec (5s) - a bounce would already have happened by now
    systemctl is-active --quiet send-to-influx \
        && fail "service is still active with nothing configured - should have exited"
    systemctl is-failed --quiet send-to-influx \
        || fail "service should report as failed (not just inactive) so monitoring notices - got: $(systemctl is-active send-to-influx)"
    restarts_1=$(systemctl show -p NRestarts --value send-to-influx)
    sleep 8
    restarts_2=$(systemctl show -p NRestarts --value send-to-influx)
    [ "$restarts_1" = "$restarts_2" ] \
        || fail "service was respawned ($restarts_1 -> $restarts_2 restarts) - RestartPreventExitStatus=1 did not take effect"
    grep -q "No sources are configured" < <(journalctl -u send-to-influx --no-pager 2>/dev/null) \
        || fail "expected the 'no sources are configured' message in the journal"
    pass "nothing configured: service logs plainly, stops, reports failed, and is not respawned by systemd"
    dpkg -P send-to-influx >/dev/null 2>&1 || dpkg -P send-to-influx
else
    echo "note: skipping nothing-configured scenario (systemd not running here)"
fi

echo "ALL PACKAGING SCENARIOS PASSED"
