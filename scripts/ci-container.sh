#!/usr/bin/env bash
# Try the built image the way an orchestrator runs it: not root, read-only root
# filesystem, no capabilities, two volumes, and a network with no way out except a
# proxy that allows the model source only (the arrangement OpsTend uses).
#
#   scripts/ci-container.sh IMAGE [cpu|vulkan]
#   PREVIOUS=ghcr.io/…:0.1.0 scripts/ci-container.sh IMAGE     also: upgrade from that image, and back to it
#
# Needs docker (or RUNTIME=podman), python3 and a network. It downloads two small models
# through the proxy: Qwen3 0.6B (397 MB, its chat template knows tools) and SmolLM2 135M
# (94 MB), both Apache-2.0.
set -euo pipefail

IMAGE=${1:?usage: ci-container.sh IMAGE [cpu|vulkan]}
VARIANT=${2:-cpu}
RUNTIME=${RUNTIME:-docker}
PREVIOUS=${PREVIOUS:-}
HERE=$(cd "$(dirname "$0")/.." && pwd)
WORK=$(mktemp -d)
MODEL=qwen3-0.6b
KEY=$(python3 -c 'import secrets; print(secrets.token_hex(24))')
# docker.io/ubuntu/squid:6.6-24.04_edge, the proxy OpsTend uses
SQUID=docker.io/ubuntu/squid@sha256:d9c34c5ab74c6dd41cf1070d9b4221aac072e67e983527ca2d41512958f77506
P=inference-ci

step() { printf '\n=== %s\n' "$*"; }
fail() {
  printf 'FAILED: %s\n' "$*" >&2
  "$RUNTIME" logs --tail 80 $P-api 2>&1 | sed 's/^/    /' >&2 || true
  "$RUNTIME" logs --tail 20 $P-egress 2>&1 | sed 's/^/    proxy: /' >&2 || true
  exit 1
}
field() { python3 -c 'import json,sys; d=json.load(sys.stdin)
for k in sys.argv[1].split("."): d=d[k]
print(d if isinstance(d,str) else json.dumps(d))' "$1"; }

cleanup() {
  "$RUNTIME" rm -f $P-api $P-egress >/dev/null 2>&1 || true
  "$RUNTIME" volume rm -f $P-models $P-state >/dev/null 2>&1 || true
  "$RUNTIME" network rm $P-sealed $P-out >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT
cleanup; mkdir -p "$WORK"

# The orchestrator's floor for every container.
FLOOR=(--cap-drop=ALL --security-opt=no-new-privileges --read-only "--tmpfs=/tmp:rw,size=64m"
       --cpus=2 --memory=2g --pids-limit=1024)

start() {  # start IMAGE [more options…]
  local image=$1; shift
  "$RUNTIME" rm -f $P-api >/dev/null 2>&1 || true
  "$RUNTIME" run -d --name $P-api "${FLOOR[@]}" --network $P-sealed --network-alias api \
    -v $P-models:/data/models -v $P-state:/data/state \
    -e HTTPS_PROXY=http://egress:3128 -e https_proxy=http://egress:3128 \
    -e HTTP_PROXY=http://egress:3128 -e http_proxy=http://egress:3128 -e NO_PROXY=localhost,127.0.0.1 \
    -e INFERENCE_NAMES=api -e INFERENCE_CLIENT=opstend "$@" "$image" >/dev/null
}

wait_for() {  # wait_for RESULT [seconds]: the result of the last start, as `status` tells it
  local wanted=$1 seconds=${2:-420} found=""
  for _ in $(seq "$seconds"); do
    if [ "$("$RUNTIME" inspect -f '{{.State.Running}}' $P-api 2>/dev/null)" != true ]; then
      fail "the container stopped while waiting for '$wanted'"
    fi
    found=$("$RUNTIME" exec $P-api inference status --format json 2>/dev/null | field last_start.result 2>/dev/null || true)
    [ "$found" = "$wanted" ] && return 0
    sleep 1
  done
  fail "waited for '$wanted', the last start says '$found'"
}

client() {  # client KEY MODEL: a client in the same network, with only what `connect` gave it
  local more=(); [ "$2" = $MODEL ] || more=(--no-tool-call)  # the second model's template knows no tools
  "$RUNTIME" run --rm --network $P-sealed "${FLOOR[@]}" -v "$HERE/scripts/smoke.py:/smoke.py:ro" \
    -v "$WORK/ca.pem:/ca.pem:ro" --entrypoint python3 "$IMAGE" \
    /smoke.py --url https://api:9444 --ca /ca.pem --key="$1" --model "$2" --wait 90 "${more[@]}"
}

inside() { "$RUNTIME" exec $P-api python3 -c "$1"; }

log() {  # log [options…]: the service's log into $WORK/log (a pipe into grep -q would end early)
  "$RUNTIME" logs "$@" $P-api > "$WORK/log" 2>&1 || true
}

step "a network without a way out, and a proxy that allows the model source only"
"$RUNTIME" network create --internal $P-sealed >/dev/null
"$RUNTIME" network create $P-out >/dev/null
cat > "$WORK/squid.conf" <<'SQUID'
http_port 3128
max_filedescriptors 4096
acl allowed dstdomain huggingface.co .hf.co
acl SSL_ports port 443
acl CONNECT method CONNECT
http_access deny CONNECT !SSL_ports
http_access allow allowed
http_access deny all
cache deny all
SQUID
"$RUNTIME" run -d --name $P-egress --network $P-out --ulimit nofile=4096:4096 --memory=128m \
  -v "$WORK/squid.conf:/etc/squid/squid.conf:ro" "$SQUID" >/dev/null
"$RUNTIME" network connect --alias egress $P-sealed $P-egress
for _ in $(seq 30); do
  "$RUNTIME" exec $P-egress bash -c 'exec 3<>/dev/tcp/127.0.0.1/3128' 2>/dev/null && break
  sleep 1
done
[ "$("$RUNTIME" inspect -f '{{.State.Running}}' $P-egress)" = true ] || fail "the proxy does not run"
"$RUNTIME" volume create $P-models >/dev/null
"$RUNTIME" volume create $P-state >/dev/null

step "first start: a model from the table, the key as a secret from the orchestrator"
start "$IMAGE" -e INFERENCE_MODELS=$MODEL -e INFERENCE_API_KEY="$KEY"
wait_for running
log; grep -q "downloading https://huggingface.co/" "$WORK/log" || fail "no download in the log"
[ "$("$RUNTIME" exec $P-api id -u)" = 10001 ] || fail "it runs as $("$RUNTIME" exec $P-api id -u), not as 10001"
"$RUNTIME" exec $P-api sh -c 'touch /app/x 2>/dev/null' && fail "the root filesystem is writable"
"$RUNTIME" exec $P-api inference connect --format json > "$WORK/connect.json"
field ca_pem < "$WORK/connect.json" > "$WORK/ca.pem"
[ "$(field url < "$WORK/connect.json")" = "https://api:9444/v1" ] || fail "connect shows $(field url < "$WORK/connect.json")"
[ "$(field api_key < "$WORK/connect.json")" = null ] || fail "connect shows a key nobody asked for"
log; grep -q "$KEY" "$WORK/log" && fail "the key is in the log"
client "$KEY" $MODEL

step "sealed in: no way out but the proxy, and the server does not know the proxy"
inside 'import urllib.request as u
try:
    u.build_opener(u.ProxyHandler({})).open("https://huggingface.co/", timeout=8)
except OSError as e:
    print("ok   no direct connection:", type(e).__name__)
else:
    raise SystemExit("FAIL a direct connection out works")'
inside 'import urllib.request as u, urllib.error
try:
    u.urlopen("https://github.com/", timeout=15)
except OSError as e:
    print("ok   the proxy refuses another host:", e)
else:
    raise SystemExit("FAIL the proxy let another host through")'
inside 'import pathlib
found = [p for p in pathlib.Path("/proc").glob("[0-9]*") if (p / "cmdline").read_bytes().split(b"\0")[0].endswith(b"/llama-server")]
assert found, "no llama-server process"
for p in found:
    env = (p / "environ").read_bytes().lower()
    assert b"proxy" not in env and b"llama_arg" not in env and b"inference_api_key" not in env, env
print("ok  ", len(found), "llama-server processes, none with a proxy, an option or the key in its environment")'

step "a second key works after the server was told"
SECOND=$("$RUNTIME" exec $P-api inference key --add second --format json | field api_key)
client "$SECOND" $MODEL
client "$KEY" $MODEL >/dev/null || fail "the first key stopped working"

step "a restart downloads nothing"
"$RUNTIME" restart $P-api >/dev/null
sleep 2
wait_for running
log --since 20s; grep -q "downloading" "$WORK/log" && fail "it downloaded again"
echo "ok"

step "a certificate close to its end is renewed at start; a client with the old authority keeps working"
"$RUNTIME" rm -f $P-api >/dev/null
"$RUNTIME" run --rm "${FLOOR[@]}" -v $P-state:/data/state --entrypoint python3 "$IMAGE" -c '
import sys; sys.path.insert(0, "/app")
from pathlib import Path
from inference import certs
store = certs.Store(Path("/data/state"))
certs.issue(store, store.names.read_text(), days=5)
print("     days left now:", certs.days_left(store.cert))'
start "$IMAGE" -e INFERENCE_MODELS=$MODEL -e INFERENCE_API_KEY="$KEY"
wait_for running
LEFT=$("$RUNTIME" exec $P-api inference status --format json | field certificate.certificate_days_left)
[ "$LEFT" -gt 800 ] || fail "the certificate has $LEFT days left"
"$RUNTIME" exec $P-api inference connect --format json | field ca_pem | cmp -s - "$WORK/ca.pem" || fail "the authority changed"
client "$KEY" $MODEL >/dev/null || fail "a client with the old authority fails"
echo "ok   renewed ($LEFT days), same authority"

step "another model from a mounted configuration file; the key as a mounted secret"
printf '%s\n' "$KEY" > "$WORK/key"; chmod 644 "$WORK/key"
start "$IMAGE" -v "$HERE/tests/ci/model-b.json:/config/inference.json:ro" \
  -v "$WORK/key:/run/secrets/api_key:ro" -e INFERENCE_API_KEY_FILE=/run/secrets/api_key
wait_for running
client "$KEY" smollm2-135m-q3

step "a model that does not load: back to the configuration that ran"
start "$IMAGE" -v "$HERE/tests/ci/broken.json:/config/inference.json:ro" -e INFERENCE_API_KEY="$KEY"
wait_for rolled_back
"$RUNTIME" exec $P-api inference status --format json | field last_start
"$RUNTIME" exec $P-api inference health --format json && fail "health says healthy although the wanted model does not run"
client "$KEY" smollm2-135m-q3 >/dev/null || fail "the previous model does not answer after going back"
echo "ok   the previous model answers"

step "the same with INFERENCE_GO_BACK=0: the start fails, for an orchestrator that goes back itself"
start "$IMAGE" -v "$HERE/tests/ci/broken.json:/config/inference.json:ro" -e INFERENCE_API_KEY="$KEY" -e INFERENCE_GO_BACK=0
CODE=$(timeout 300 "$RUNTIME" wait $P-api)
[ "$CODE" = 1 ] || fail "exit code $CODE, expected 1"
echo "ok   exit code 1"

step "backup, loss of the state volume, restore: keys and authority are back"
start "$IMAGE" -v "$HERE/tests/ci/model-b.json:/config/inference.json:ro" -e INFERENCE_API_KEY="$KEY"
wait_for running
"$RUNTIME" exec $P-api inference backup --to - > "$WORK/backup.tar.gz"
"$RUNTIME" rm -f $P-api >/dev/null
"$RUNTIME" volume rm $P-state >/dev/null
"$RUNTIME" volume create $P-state >/dev/null
"$RUNTIME" run --rm -i "${FLOOR[@]}" -v $P-state:/data/state -v "$HERE/tests/ci/model-b.json:/config/inference.json:ro" \
  "$IMAGE" restore --from - --format json < "$WORK/backup.tar.gz"
start "$IMAGE" -v "$HERE/tests/ci/model-b.json:/config/inference.json:ro"
wait_for running
client "$SECOND" smollm2-135m-q3 >/dev/null || fail "a restored key or the restored authority does not work"
echo "ok   a key made before the backup works with the authority from before the backup"

if [ "$VARIANT" = vulkan ]; then
  # Everything above ran on the CPU: llama.cpp's Vulkan build takes only real GPUs unless
  # told otherwise, and this machine has none. Here it is told to use Mesa's software
  # device for four layers. llama.cpp does not log where layers went at its normal
  # verbosity, so this shows only: the build finds the device, loads and answers.
  step "the Vulkan build finds Mesa's software device when it is named, and answers with four layers given to it"
  start "$IMAGE" -v "$HERE/tests/ci/vulkan.json:/config/inference.json:ro" -e INFERENCE_API_KEY="$KEY" \
    -e INFERENCE_VULKAN_DEVICES=0
  wait_for running 900
  "$RUNTIME" exec $P-api /opt/inference/current/llama-server --list-devices > "$WORK/devices" 2>&1 || true
  grep -q "Vulkan0" "$WORK/devices" && fail "the software device is used without being named: $(cat "$WORK/devices")"
  "$RUNTIME" exec -e GGML_VK_VISIBLE_DEVICES=0 $P-api /opt/inference/current/llama-server --list-devices > "$WORK/devices" 2>&1 || true
  grep "Vulkan0: llvmpipe" "$WORK/devices" || fail "llama.cpp does not find the software device: $(cat "$WORK/devices")"
  inside 'import pathlib
found = [p for p in pathlib.Path("/proc").glob("[0-9]*") if (p / "cmdline").read_bytes().split(b"\0")[0].endswith(b"/llama-server")]
assert found and all(b"GGML_VK_VISIBLE_DEVICES=0" in (p / "environ").read_bytes() for p in found), "the device was not named to llama-server"
assert any(b"--n-gpu-layers\x004" in (p / "cmdline").read_bytes() for p in found), "no model process was given four layers"
print("ok   the model process has the device and four layers for it")'
  client "$KEY" smollm2-135m-q3
fi

if [ -n "$PREVIOUS" ]; then
  step "upgrade from $PREVIOUS on the same volumes, and back"
  start "$PREVIOUS" -e INFERENCE_MODELS=$MODEL -e INFERENCE_API_KEY="$KEY"
  wait_for running
  "$RUNTIME" exec $P-api inference status --format json | field last_start.engine
  start "$IMAGE" -e INFERENCE_MODELS=$MODEL -e INFERENCE_API_KEY="$KEY"
  wait_for running
  "$RUNTIME" exec $P-api inference status --format json | field last_start.engine
  "$RUNTIME" exec $P-api inference connect --format json | field ca_pem | cmp -s - "$WORK/ca.pem" || fail "the authority changed"
  client "$SECOND" $MODEL >/dev/null || fail "the new image does not answer on the released image's data"
  start "$PREVIOUS" -e INFERENCE_MODELS=$MODEL -e INFERENCE_API_KEY="$KEY"
  wait_for running
  client "$SECOND" $MODEL >/dev/null || fail "the released image does not answer on the new image's data"
  echo "ok   the new image runs on the released image's data and the released image on the new one's; keys and authority stay"
fi

step "the hosts the proxy was asked for (everything the service needed from outside)"
"$RUNTIME" logs $P-egress 2>&1 | awk '$7 ~ /:443$/ {print $4, $7}' | sort | uniq -c

printf '\nall container checks passed (%s, %s)\n' "$VARIANT" "$RUNTIME"
