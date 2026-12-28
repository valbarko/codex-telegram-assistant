#!/usr/bin/env bash
# Run only from a new root-owned staging directory containing reviewed files.
# No GitHub credentials are needed here. Registration is a separate step.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
[[ $(id -u) == 0 && $(hostname) == gmk-prod-1 && $(stat -c '%u:%a' .) == 0:700 ]]
readonly account=telo-ci-targeted
readonly install_root=/opt/actions-runner-val-ci/telo-targeted
readonly home=/var/lib/telo-ci-targeted
readonly library=/usr/local/libexec/shared-ci-queue.py
readonly queue_before=a18c07f424188cefaea5d08a693d772d9ed5a4854287373a736c7fcaa36092b5
readonly version=2.338.2
readonly distribution=actions-runner-linux-x64-$version.tar.gz
readonly digest=baebf204307bac6193480852732f0aba2ae97b6c5597c244f4d5558390147c40
units=(telo-ci-targeted.service telo-targeted-network.service telo-targeted-health.service telo-targeted-health.timer
       telo-ci-watch.service telo-ci-watch.timer)
units_root=/etc/systemd/system
state=/etc/tmpfiles.d/telo-ci-targeted.conf
for f in "$install_root" "$home" "$state" /run/shared-ci-queue/telo-ci-targeted.service \
         /usr/local/libexec/telo-targeted-{db,health}.py /usr/local/libexec/telo-ci-watch.py "${units[@]/#/$units_root/}"; do
    [[ ! -e $f && ! -L $f ]] || { echo "Existing resource: $f" >&2; exit 1; }
done
if id "$account" >/dev/null 2>&1; then exit 1; fi
echo "$queue_before  $library" | sha256sum -c -
systemctl is-active --quiet system-valci.slice
test -r /opt/telo-api-guard/current/notify.py
python3 -ISB - <<'PY'
import json
from pathlib import Path
assert json.loads(Path('/etc/shared-ci-queue-slots.json').read_text()) == {'slots': 2}
assert all(Path('/run/shared-ci-queue', f).is_file() for f in ('admission.lock', 'slot.lock', 'slot-2.lock'))
PY
python3 -ISB telo-targeted-db.py --check
if [[ ! -e $distribution ]]; then
    curl -fsSL --max-time 240 --proto '=https' --proto-redir '=https' \
         "https://github.com/actions/runner/releases/download/v$version/$distribution" -o "$distribution"
fi
echo "$digest  $distribution" | sha256sum -c -
useradd --system --user-group --no-create-home --home-dir "$home" --shell /usr/sbin/nologin "$account"
install -d -o "$account" -g "$account" -m 0700 "$install_root" "$home"
# Unpack as the service account. Do not copy any registration or user-controlled code.
runuser -u "$account" -- tar --no-same-owner -xz -C "$install_root" < "$distribution"
runuser -u "$account" -- install -m 0700 "$install_root/bin/runsvc.sh" "$install_root/runsvc.sh"
for unit in "${units[@]}"; do install -m 0644 "$unit" "$units_root/$unit"; done
install -m 0755 telo-targeted-{health,db}.py telo-ci-watch.py /usr/local/libexec/
echo 'd /run/shared-ci-queue/telo-ci-targeted.service 2750 telo-ci-targeted shared-ci-queue -' > "$state"
chmod 0644 "$state"
systemd-tmpfiles --create "$state"
systemctl daemon-reload
systemd-analyze verify "${units[@]}"
systemctl start telo-targeted-network.service
systemctl start telo-targeted-health.service
test -f /run/telo-targeted-health/ready
cp -p "$library" queue.original
# Update only the hook code. Never unlink the shared lock files, restart
# existing listeners, run the common installer or alter global limits.
(
    flock -x -w 10 9
    echo "$queue_before  $library" | sha256sum -c -
    install -m 0755 shared-ci-queue.py "$library.new-$$"
    mv -T "$library.new-$$" "$library"
) 9</run/shared-ci-queue/admission.lock
systemctl enable --now telo-targeted-health.timer
echo "Ready for repository-only registration. Start the new listener after registration."

echo "After registration and listener checks, run systemctl enable --now telo-ci-watch.timer"
