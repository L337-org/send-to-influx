# The RPM's metadata and install scripts.  Built by build-rpm.sh, which assembles the files with
# payload.sh and passes the values below; not usable with rpmbuild on its own.
%{!?johomu_version:%{error:build this with packaging/rpm/build-rpm.sh}}

# The files are finished when they get here.  The build host's own steps would compile bytecode
# for its Python alone, rewrite the venv's shebangs, and strip extensions for other architectures.
%global __os_install_post %{nil}
%global debug_package %{nil}
%global _build_id_links none
# Named because Ubuntu's rpmbuild defaults to gzip, which makes the package half as big again.
%global _binary_payload w19.zstdio
# One package for every architecture: it carries compiled extensions for each (see payload.sh).
%global _binaries_in_noarch_packages_terminate_build 0

Name:           johomu
Version:        %{johomu_version}
Release:        1
Summary:        Collects data from smart home / energy devices and writes it to InfluxDB
License:        MIT
URL:            https://github.com/L337-org/johomu
Vendor:         L337-org
BuildArch:      noarch

# Off, because it would require the libraries of every bundled extension, for every architecture
# and Python at once.  What the package needs is listed here instead.
AutoReqProv:    no
Requires:       python3 >= 3.%{johomu_python_min}
Requires:       python3 < 3.%{johomu_python_end}
# What the scripts below run.  systemd is not required, as in the .deb: each call is guarded.
# tests/test_repo_hygiene.py checks these against the scripts.
Requires(pre):  glibc-common
Requires(pre):  shadow-utils
Requires(post): coreutils
Requires(post): findutils
Requires(post): util-linux
Requires(postun): coreutils
Suggests:       mosquitto
# %%pre creates these.  rpm 4.19 and later make a package that gives files to a user require that
# user, by these names, when they build it.
Provides:       user(johomu)
Provides:       group(johomu)

%description
johomu polls Hue, MyEnergi, Octopus, Open-Meteo, National Grid Carbon
Intensity, Nuki smart locks (via MQTT) and Speedtest sources and writes the
results to InfluxDB using the line protocol, for visualisation in Grafana.

The service is not enabled or started by installing it, because it needs
configuring first: see the README at the address above.

%install
cp -a %{johomu_payload}/. %{buildroot}/

%files
%defattr(-,root,root,-)
/opt/johomu
/usr/share/johomu
/usr/sbin/johomu
/usr/sbin/johomu-set-credential
/usr/lib/systemd/system/johomu.service
# The directories only.  The files made in them are configuration, credentials and state, which
# removing the package leaves in place: RPM has no purge to delete them with.  They are not listed,
# even as %%ghost, because a listed file is deleted with the package.
%dir /etc/johomu
%dir %attr(0700,root,root) /etc/johomu/credstore.encrypted
%dir %attr(0700,johomu,johomu) /var/lib/johomu

%pre
getent group johomu >/dev/null || groupadd -r johomu || exit 1
getent passwd johomu >/dev/null \
    || useradd -r -g johomu -d /nonexistent -M -s /sbin/nologin -c "johomu service" johomu || exit 1

%post
# The extensions built once per architecture carry no architecture in their names, so both are
# staged as <name>.so.<arch> (see payload.sh), and this links the host's own into place.  On any
# other architecture nothing is linked, and only the MCP server is unavailable.
arch="$(uname -m)"
find /opt/johomu/venv/lib/python3/site-packages -name "*.so.$arch" -type f | while read -r staged; do
    ln -sfn "$(basename "$staged")" "${staged%%".$arch"}"
done

# Copied only if missing, so an upgrade or a reinstall never touches a configured file.  Not
# %%config files, because johomu-set-credential and the service write to them.
# root:johomu 640: the service reads the fixed settings and cannot change them.
if [ ! -e /etc/johomu/settings.yaml ] && [ ! -L /etc/johomu/settings.yaml ]; then
    install -m 640 -o root -g johomu /usr/share/johomu/example_settings.yaml /etc/johomu/settings.yaml
fi
# As the service user, who owns this directory: root writing here could be steered elsewhere by a
# link planted in it.
if [ ! -e /var/lib/johomu/collectors.yaml ] && [ ! -L /var/lib/johomu/collectors.yaml ]; then
    runuser -u johomu -- cp /usr/share/johomu/example_collectors.yaml /var/lib/johomu/collectors.yaml
fi

%preun
if [ "$1" -eq 0 ] && command -v systemctl >/dev/null 2>&1; then
    systemctl --no-reload disable --now johomu.service >/dev/null 2>&1 || :
fi

%postun
if [ "$1" -eq 0 ]; then
    # What the package did not install there: the links %%post made, and any bytecode root's own
    # runs left.  Nothing a user made lives under it.
    rm -rf /opt/johomu/venv/lib
    rmdir /opt/johomu/venv /opt/johomu 2>/dev/null || :
fi
if [ -d /run/systemd/system ]; then
    systemctl daemon-reload || :
fi

%posttrans
# Here and not in %%post, because an upgrade removes the old version's files after the new %%post
# has run, and a service restarted before that could load some of each.  Only a service that was
# running, or waiting to be restarted after a crash, is restarted.
if [ -d /run/systemd/system ]; then
    systemctl daemon-reload || :
    systemctl try-restart johomu.service \
        || echo "johomu: the service could not be restarted after the upgrade; check 'systemctl status johomu'." >&2
fi
