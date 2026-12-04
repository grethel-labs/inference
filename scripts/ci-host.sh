#!/usr/bin/env bash
# Try the host installer for real: apt, systemd, nftables, a real engine (CPU) and a
# small real model, on a machine that may be thrown away (a CI runner). Root through
# sudo. Not what the README's measurements come from: no GPU here.
#
#   scripts/ci-host.sh
set -euo pipefail

HERE=$(cd "$(dirname "$0")/.." && pwd)
WORK=$(mktemp -d)
ARCH=$(case "$(uname -m)" in x86_64) echo x64 ;; aarch64) echo arm64 ;; esac)
QWEN=https://huggingface.co/unsloth/Qwen3-0.6B-GGUF/resolve/50968a4468ef4233ed78cd7c3de230dd1d61a56b
SMOL=https://huggingface.co/bartowski/SmolLM2-135M-Instruct-GGUF/resolve/09816acd5d99df7be770d85ea30822623dab342c

step() { printf '\n=== %s\n' "$*"; }
fail() { printf 'FAILED: %s\n' "$*" >&2; sudo journalctl -u inference -n 60 --no-pager 2>&1 | sed 's/^/    /' >&2 || true; exit 1; }
svc() { local op=$1; shift; sudo python3 "$HERE/bin/service" "$op" --config "${CONFIG:-$WORK/a.json}" --format json "$@"; }
field() { python3 -c 'import json,sys; d=json.load(sys.stdin)
for k in sys.argv[1].split("."): d=d[k]
print(d if isinstance(d,str) else json.dumps(d))' "$1"; }

config() {  # config FILE BUILD SHA256 MODEL-ID MODEL-URL MODEL-SHA MODEL-SIZE
  cat > "$1" <<JSON
{
  "service": "inference",
  "environment": "ci",
  "engine": {"name": "llama.cpp", "build": "$2", "backend": "cpu", "arch": "$ARCH", "sha256": "$3"},
  "listen": {"host": "0.0.0.0", "port": 9444, "names": ["localhost"], "allow_from": ["127.0.0.0/8"]},
  "models": [
    {"id": "$4", "license": "apache-2.0", "tools": false, "default": true, "template": "$(case $4 in qwen3*) echo qwen3 ;; *) echo chatml ;; esac)",
     "model": {"url": "$5", "sha256": "$6", "size": $7},
     "options": {"ctx-size": 4096, "parallel": 1, "reasoning": "off"}}
  ]
}
JSON
}
# Two engine builds (upstream v1.0.0 and a later one), two models (Qwen3 0.6B, whose chat
# template knows tools, and SmolLM2 135M), and a file that is no model.
if [ "$ARCH" = x64 ]; then
  OLD=0bc1f091e8916102b6d8f2cf944233a620e90a0f856c72d0ce41150c65c2e72e
  NEW=7dd1899af7f0ddda42920d383b7dcda7097c1e5e45fcef582b68ea66badb46de
else
  OLD=dc7aa17a67884619b7223870aca9fd6addbc01717713b04a714add1c31137359
  NEW=cdc29168b4a214c5e4c796c8218694b7ece9317ddf1e1641b4325b0f0dd6eaa3
fi
config "$WORK/a.json" b12359 "$OLD" qwen3-0.6b "$QWEN/Qwen3-0.6B-Q4_K_M.gguf" \
  ac2d97712095a558e31573f62f466a3f9d93990898b0ec79d7c974c1780d524a 396705472
config "$WORK/b.json" b12464 "$NEW" smollm2-135m-q3 "$SMOL/SmolLM2-135M-Instruct-Q3_K_M.gguf" \
  0b431be309b25c9496463b3362d89a7156c44cdd899ee64f1390f11a059188ef 93510496
config "$WORK/broken.json" b12464 "$NEW" not-a-model "$SMOL/README.md" \
  09b1f05942d11f5c47aac9789dde6fa8e431cdd541028532a7fb6f1c0e63d939 10039

smoke() {  # smoke KEY MODEL
  local more=(); [ "$2" = qwen3-0.6b ] || more=(--no-tool-call)
  python3 "$HERE/scripts/smoke.py" --url https://localhost:9444 --ca "$WORK/ca.pem" --key="$1" --model "$2" --wait 60 "${more[@]}"
}

step "plan and apply"
svc plan | field steps
svc apply | tee "$WORK/apply.json" | field changed
svc apply | field changed | grep -q nothing || fail "a second apply changed something"
svc health | field result | grep -qx healthy || fail "not healthy"
svc connect --client ci > "$WORK/connect.json"
field ca_pem < "$WORK/connect.json" > "$WORK/ca.pem"
KEY=$(field api_key < "$WORK/connect.json")
smoke "$KEY" qwen3-0.6b

step "the fence: the service cannot connect out, and only the service reaches the model processes"
sudo -u inference python3 -c 'import socket
try:
    socket.create_connection(("github.com", 443), 8)
except OSError as e:
    print("ok   the service user cannot connect out:", e)
else:
    raise SystemExit("FAIL the service user can connect out")'
python3 -c 'import socket; socket.create_connection(("github.com", 443), 8); print("ok   others still can")'
CHILDREN=$(sudo ss -ltnpH | awk '/llama-server/ && $4 !~ /:9444$/ {n=split($4, a, ":"); print a[n]}' | sort -u)
[ -n "$CHILDREN" ] || fail "found no model process listening"
for port in $CHILDREN; do
  if curl -s -m 5 -o /dev/null "http://127.0.0.1:$port/health"; then fail "another user reaches the model process on port $port"; fi
  sudo curl -s -m 5 -o /dev/null -w "ok   port $port: refused to others, root gets %{http_code}\n" "http://127.0.0.1:$port/health" \
    || fail "root does not reach the model process on port $port (is the rule too strict?)"
done
smoke "$KEY" qwen3-0.6b >/dev/null || fail "the router no longer reaches its model process"

step "upgrade: a newer pinned engine and another model"
CONFIG=$WORK/b.json svc upgrade | tee "$WORK/upgrade.json" | field result | grep -qx upgraded || fail "$(cat "$WORK/upgrade.json")"
cat "$WORK/upgrade.json"; echo
readlink /opt/inference/current | grep -q b12464 || fail "the engine is $(readlink /opt/inference/current)"
smoke "$KEY" smollm2-135m-q3

step "upgrade to a model that does not load: back to what ran"
set +e; CONFIG=$WORK/broken.json svc upgrade > "$WORK/back.json"; CODE=$?; set -e
cat "$WORK/back.json"; echo
[ "$CODE" = 1 ] || fail "exit code $CODE, expected 1"
[ "$(field result < "$WORK/back.json")" = rolled_back ] || fail "not rolled back"
[ "$(field running_healthy < "$WORK/back.json")" = true ] || fail "what runs after going back is not healthy"
smoke "$KEY" smollm2-135m-q3 >/dev/null || fail "the previous model does not answer after going back"
echo "ok   the previous model answers"

step "upgrade back to the older engine: the way back for an engine"
svc upgrade | field result | grep -qx upgraded || fail "could not go back to b12359"
readlink /opt/inference/current | grep -q b12359 || fail "the engine is $(readlink /opt/inference/current)"
smoke "$KEY" qwen3-0.6b >/dev/null || fail "not answering on the older engine"
echo "ok"

step "certificate renewal: by hand, and by the timer when it is due; the client's authority stays"
svc certificate --renew | field changed
smoke "$KEY" qwen3-0.6b >/dev/null || fail "a client with the old authority fails after renewal"
systemctl is-enabled inference-renew.timer >/dev/null || fail "the renewal timer is not enabled"
sudo python3 -c '
import sys; sys.path.insert(0, "/opt/inference/tool")
from pathlib import Path
from inference import certs
store = certs.Store(Path("/etc/inference"))
certs.issue(store, store.names.read_text(), days=5)'
sudo systemctl restart inference.service
sudo systemctl start inference-renew.service || fail "the renewal service failed"
LEFT=$(svc certificate | field certificate_days_left)
[ "$LEFT" -gt 800 ] || fail "the timer's run left $LEFT days"
smoke "$KEY" qwen3-0.6b >/dev/null || fail "a client with the old authority fails after the timer renewed"
echo "ok   renewed by the timer's service ($LEFT days), same authority"

step "backup, destroy with everything, apply, restore: the old key and authority work again"
svc backup --to "$WORK/backup.tar.gz" | field files
sudo stat -c '%a' "$WORK/backup.tar.gz" | grep -qx 600 || fail "the backup is readable by others"
svc destroy --purge | field result
svc apply | field changed
svc restore --from "$WORK/backup.tar.gz" | field files
smoke "$KEY" qwen3-0.6b >/dev/null || fail "the restored key or authority does not work"
echo "ok"

step "upgrade --prune removes the engine and model that are no longer named"
CONFIG=$WORK/b.json svc upgrade --prune | tee "$WORK/prune.json" | field result | grep -qx upgraded || fail "$(cat "$WORK/prune.json")"
field removed < "$WORK/prune.json"
[ "$(find /opt/inference/engine -mindepth 1 -maxdepth 1 | wc -l)" = 1 ] || fail "engines left"
[ "$(find /var/lib/inference/models -name '*.gguf' | wc -l)" = 1 ] || fail "models left"

step "ClamAV on (\"malware_scan\": \"on\"): the distribution's packages, its signatures, a download scanned as user clamav"
python3 -c 'import json,sys; c=json.load(open(sys.argv[1])); c["malware_scan"]="on"; json.dump(c, open(sys.argv[2], "w"))' \
  "$WORK/b.json" "$WORK/scan.json"
sudo systemctl stop inference.service
sudo rm -f /var/lib/inference/models/*.gguf /var/lib/inference/models/.screening.json  # downloaded again, into quarantine
set +e; CONFIG=$WORK/scan.json svc apply > "$WORK/scan-apply.json"; CODE=$?; set -e
cat "$WORK/scan-apply.json"; echo
dpkg-query -W clamav clamav-freshclam || fail "ClamAV was not installed"
if [ "$CODE" != 0 ]; then
  # ClamAV's CDN limits clients by address; shared cloud runners are named as likely to be.
  sudo journalctl -u clamav-freshclam -n 30 --no-pager 2>&1 | tee "$WORK/freshclam.log" > /dev/null || true
  sed 's/^/    /' "$WORK/freshclam.log"
  grep -Eq "429|403|cool-down|rate limit" "$WORK/freshclam.log" || fail "apply failed, and not because the CDN limited this runner"
  grep -q "ClamAV has no signatures yet" "$WORK/scan-apply.json" || fail "without signatures the download was not refused"
  echo "NOT VERIFIED on this run: ClamAV's CDN refused this runner (rate limit); the download was refused, as it must be"
  CONFIG=$WORK/b.json svc apply | field changed  # back to what ran, without the scan
else
  sudo python3 -c 'import json; r = json.load(open("/var/lib/inference/models/.screening.json"))
found = [v["clamav"] for v in r.values() if v.get("result") == "passed"]
assert found and all(c["result"] == "clean" for c in found), r
print("ok   downloaded into quarantine and scanned by ClamAV:", found)'
  CONFIG=$WORK/scan.json svc status | field malware_scan
  smoke "$KEY" smollm2-135m-q3 >/dev/null || fail "the scanned model does not answer"
  # The EICAR test string, made here in a folder only root can open: clamscan, as user
  # clamav, reads it through the descriptor it is handed. Never a file of the repository.
  # shellcheck disable=SC2016 # Python, not the shell
  sudo python3 -c '
import sys, tempfile
sys.path.insert(0, "/opt/inference/tool")
from pathlib import Path
from inference import malware
closed = Path(tempfile.mkdtemp())
sample = closed / "sample.txt"
sample.write_text("X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR" + "-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*")
found = malware.for_host().scan(sample, closed / "work")
assert found["result"] == "found" and "Eicar" in found["signature"], found
print("ok   found as user clamav through the descriptor, in a folder of mode", oct(closed.stat().st_mode & 0o777), ":", found["signature"])
sample.unlink()' || fail "the scan of the EICAR test string on the host"
fi

step "status and destroy"
CONFIG=$WORK/b.json svc status
CONFIG=$WORK/b.json svc destroy --purge | field result
systemctl is-active inference.service >/dev/null && fail "still running"
sudo nft list table inet inference >/dev/null 2>&1 && fail "the fence is still there"
printf '\nall host checks passed\n'
