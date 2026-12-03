#!/usr/bin/env bash
# Start the image with rootless Podman and the options OpsTend gives every container
# (its own user namespace, no capabilities beyond OpsTend's fixed five, read-only root
# filesystem, a 64 MB /tmp, named volumes), then try it as a client.
#
#   scripts/ci-podman.sh IMAGE
set -euo pipefail

IMAGE=${1:?usage: ci-podman.sh IMAGE}
HERE=$(cd "$(dirname "$0")/.." && pwd)
WORK=$(mktemp -d)
KEY=$(python3 -c 'import secrets; print(secrets.token_hex(24))')
P=inference-ci

cleanup() {
  podman rm -f $P-api >/dev/null 2>&1 || true
  podman volume rm -f $P-models $P-state >/dev/null 2>&1 || true
  podman secret rm $P-key >/dev/null 2>&1 || true
}
trap cleanup EXIT
cleanup

printf '%s' "$KEY" | podman secret create $P-key - >/dev/null
podman run --detach --replace --name $P-api \
  --cap-drop=ALL --cap-add=CHOWN,SETUID,SETGID,FOWNER,DAC_OVERRIDE \
  --sysctl=net.ipv4.ip_unprivileged_port_start=0 --security-opt=no-new-privileges --userns=auto \
  --cpus=2 --memory=2g --pids-limit=1024 --read-only "--tmpfs=/tmp:rw,size=64m" \
  --volume $P-models:/data/models:Z --volume $P-state:/data/state:Z \
  --env INFERENCE_CLIENT=opstend --env INFERENCE_GO_BACK=0 --env INFERENCE_PRUNE=1 \
  --env INFERENCE_MODELS=smollm2-135m-instruct --env INFERENCE_NAMES=localhost \
  --secret $P-key,type=env,target=INFERENCE_API_KEY \
  --publish 127.0.0.1:9444:9444/tcp "$IMAGE" >/dev/null

for _ in $(seq 420); do
  [ "$(podman inspect -f '{{.State.Running}}' $P-api)" = true ] || { podman logs $P-api; echo "FAILED: the container stopped" >&2; exit 1; }
  podman exec $P-api inference status --format json 2>/dev/null | grep -q '"result": "running"' && break
  sleep 1
done
podman exec $P-api inference connect --format json \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["ca_pem"], end="")' > "$WORK/ca.pem"
python3 "$HERE/scripts/smoke.py" --url https://localhost:9444 --ca "$WORK/ca.pem" --key "$KEY" \
  --model smollm2-135m-instruct --wait 60
podman exec $P-api id
podman top $P-api huser user args | head -5
# A one-off command beside the running service, as OpsTend runs an adapter's actions.
podman run --rm --userns=container:$P-api --volumes-from $P-api --read-only --cap-drop=ALL \
  --env INFERENCE_MODELS=smollm2-135m-instruct --env INFERENCE_NAMES=localhost \
  '--entrypoint=["inference"]' "$IMAGE" connect --format json \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["ca_pem"] and d["url"] == "https://localhost:9444/v1", d; print("ok   the connection data can be read by a one-off command:", d["url"], [m["id"] for m in d["models"]])'
printf '\nall podman checks passed\n'
