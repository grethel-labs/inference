#!/usr/bin/env bash
# Try the gateway image with the engine image as one application, the way OpsTend runs
# it: both in a network with no way out but a proxy that allows listed hosts only, the
# gateway the only service with a published port, the engine reachable by its name.
# Nothing signs in anywhere: the subscription CLIs are run for their version, their
# status and their sandbox only.
#
#   scripts/ci-gateway.sh GATEWAY_IMAGE ENGINE_IMAGE
#   RUNTIME=podman scripts/ci-gateway.sh …     also with OpsTend's user namespace and capabilities
#
# Needs docker (or podman), python3 and a network. It downloads Qwen3 0.6B (397 MB) into
# the engine and Google's Antigravity CLI (about 100 MB) into the gateway's tools volume.
set -euo pipefail

GATEWAY=${1:?usage: ci-gateway.sh GATEWAY_IMAGE ENGINE_IMAGE}
ENGINE=${2:?usage: ci-gateway.sh GATEWAY_IMAGE ENGINE_IMAGE}
RUNTIME=${RUNTIME:-docker}
HERE=$(cd "$(dirname "$0")/.." && pwd)
WORK=$(mktemp -d)
MODEL=qwen3-0.6b
secret() { python3 -c 'import secrets; print(secrets.token_urlsafe(32))'; }
KEY=$(secret); ADMIN=$(secret); SEAL=$(secret); ENGINE_KEY=$(secret)
# docker.io/ubuntu/squid:6.6-24.04_edge, the proxy OpsTend uses
SQUID=docker.io/ubuntu/squid@sha256:d9c34c5ab74c6dd41cf1070d9b4221aac072e67e983527ca2d41512958f77506
P=gateway-ci

step() { printf '\n=== %s\n' "$*"; }
fail() {
  printf 'FAILED: %s\n' "$*" >&2
  for c in gateway engine egress; do
    "$RUNTIME" logs --tail 60 $P-$c 2>&1 | sed "s/^/    $c: /" >&2 || true
  done
  exit 1
}
field() { python3 -c 'import json,sys; d=json.load(sys.stdin)
for k in sys.argv[1].split("."): d=d[int(k)] if isinstance(d, list) else d[k]
print(d if isinstance(d,str) else json.dumps(d))' "$1"; }

cleanup() {
  "$RUNTIME" rm -f $P-gateway $P-engine $P-egress >/dev/null 2>&1 || true
  "$RUNTIME" volume rm -f $P-models $P-engine-state $P-state $P-tools >/dev/null 2>&1 || true
  "$RUNTIME" network rm $P-sealed $P-out >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT
cleanup; mkdir -p "$WORK"

# The orchestrator's floor for every container; with podman also OpsTend's user
# namespace and its five capabilities.
FLOOR=(--cap-drop=ALL --security-opt=no-new-privileges --read-only "--tmpfs=/tmp:rw,size=64m"
       --cpus=2 --pids-limit=1024)
if [ "$RUNTIME" = podman ]; then
  FLOOR+=(--userns=auto "--cap-add=CHOWN,SETUID,SETGID,FOWNER,DAC_OVERRIDE")
fi
PROXY=(-e HTTPS_PROXY=http://egress:3128 -e https_proxy=http://egress:3128
       -e HTTP_PROXY=http://egress:3128 -e http_proxy=http://egress:3128 -e "NO_PROXY=localhost,127.0.0.1,engine,gateway")

step "a network without a way out, and a proxy that allows the hosts of the adapter only"
"$RUNTIME" network create --internal $P-sealed >/dev/null
"$RUNTIME" network create $P-out >/dev/null
# The union of the adapter's egress hosts (integration/opstend/inference-gateway.yaml).
HOSTS=$(sed -n '/^ *egress_hosts:/,/^ *[a-z_]*:/s/^ *- *//p' "$HERE/integration/opstend/inference-gateway.yaml" | tr -d '"' | tr '\n' ' ')
[ -n "$HOSTS" ] || fail "no egress hosts in the adapter"
echo "     allowed: $HOSTS"
cat > "$WORK/squid.conf" <<SQUID
http_port 3128
max_filedescriptors 4096
acl allowed dstdomain $(for h in $HOSTS; do case $h in \*.*) printf '%s ' "${h#\*}" ;; *) printf '%s ' "$h" ;; esac; done)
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
for v in models engine-state state tools; do "$RUNTIME" volume create $P-$v >/dev/null; done

step "the engine: internal only, its control API on, the model from the table"
"$RUNTIME" run -d --name $P-engine "${FLOOR[@]}" --memory=2g --network $P-sealed --network-alias engine \
  -v $P-models:/data/models -v $P-engine-state:/data/state "${PROXY[@]}" \
  -e INFERENCE_NAMES=engine -e INFERENCE_MODELS=$MODEL -e INFERENCE_MODELS_MAX=1 -e INFERENCE_CONTROL_PORT=9446 \
  -e INFERENCE_CLIENT=gateway -e INFERENCE_API_KEY="$ENGINE_KEY" "$ENGINE" >/dev/null

step "the gateway: the one published port"
"$RUNTIME" run -d --name $P-gateway "${FLOOR[@]}" --memory=1g --network $P-sealed --network-alias gateway \
  -v $P-state:/data/state -v $P-tools:/data/tools "${PROXY[@]}" \
  -e GATEWAY_API_KEY="$KEY" -e GATEWAY_ADMIN_PASSWORD="$ADMIN" -e GATEWAY_SECRET_KEY="$SEAL" \
  -e GATEWAY_ENGINE_URL=https://engine:9444 -e GATEWAY_ENGINE_KEY="$ENGINE_KEY" -e GATEWAY_NAMES=gateway \
  "$GATEWAY" >/dev/null

for _ in $(seq 600); do
  [ "$("$RUNTIME" inspect -f '{{.State.Running}}' $P-engine)" = true ] || fail "the engine stopped"
  [ "$("$RUNTIME" inspect -f '{{.State.Running}}' $P-gateway)" = true ] || fail "the gateway stopped"
  "$RUNTIME" exec $P-engine inference status --format json 2>/dev/null | grep -q '"result": "running"' && break
  sleep 1
done
for _ in $(seq 60); do
  "$RUNTIME" exec $P-gateway gateway health > /dev/null 2>&1 && break
  sleep 1
done
[ "$("$RUNTIME" exec $P-gateway id -u)" = 10001 ] || fail "the gateway runs as $("$RUNTIME" exec $P-gateway id -u)"
"$RUNTIME" exec $P-gateway sh -c 'touch /app/x 2>/dev/null' && fail "the root filesystem is writable"
echo "ok   both run"

step "the connection action, as OpsTend reads it"
for _ in $(seq 60); do
  # Address and authority come at once; the models once the engine has loaded one.
  "$RUNTIME" exec $P-gateway gateway connection > "$WORK/connection.json" 2>/dev/null \
    && field models.0.id < "$WORK/connection.json" > /dev/null 2>&1 && break
  sleep 2
done
cat "$WORK/connection.json"; echo
field ca_pem < "$WORK/connection.json" > "$WORK/ca.pem"
[ "$(field url < "$WORK/connection.json")" = "https://gateway:9445/v1" ] || fail "the address is $(field url < "$WORK/connection.json")"
[ "$(field models.0.id < "$WORK/connection.json")" = "local:$MODEL" ] || fail "the first model is not local:$MODEL"
for s in "$KEY" "$ADMIN" "$SEAL" "$ENGINE_KEY"; do grep -q -- "$s" "$WORK/connection.json" && fail "a secret is in the action's output"; done
echo "ok"

client() {  # client ARGS…: a client in the same network with only the authority
  "$RUNTIME" run --rm --network $P-sealed "${FLOOR[@]}" -v "$HERE/scripts:/s:ro" -v "$WORK:/w:ro" \
    --entrypoint python3 "$GATEWAY" "$@"
}

step "a client through the gateway to the engine: an answer and a tool call"
client /s/smoke.py --url https://gateway:9445 --ca /w/ca.pem --key="$KEY" --model "local:$MODEL" --wait 60 --gateway

step "the model list, aliases, keys and the management API"
cat > "$WORK/api.py" <<'PY'
import json, ssl, sys, urllib.error, urllib.request
key, admin, model = sys.argv[1:4]
context = ssl.create_default_context(cafile="/w/ca.pem")
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context))
def call(method, path, token, body=None, headers=None):
    request = urllib.request.Request("https://gateway:9445" + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"authorization": f"Bearer {token}", "content-type": "application/json", **(headers or {})})
    try:
        with opener.open(request, timeout=120) as answer:
            return answer.status, json.loads(answer.read() or b"{}"), {k.lower(): v for k, v in answer.headers.items()}
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}"), {k.lower(): v for k, v in exc.headers.items()}
status, found, _ = call("GET", "/v1/models", key)
ids = [m["id"] for m in found["data"]]
assert status == 200 and found["scope"] == "local" and f"local:{model}" in ids and "local:high" in ids, found
entry = next(m for m in found["data"] if m["id"] == f"local:{model}")
assert entry["loaded"] and entry["memory_mb"] and entry["size_bytes"] and "scores" in entry, entry
status, found, headers = call("POST", "/v1/chat/completions", key,
    {"model": "local:high", "messages": [{"role": "user", "content": "Say OK."}], "max_tokens": 8})
assert status == 200 and headers.get("x-model-resolved") == f"local:{model}" and found["model"] == f"local:{model}", (status, found, headers)
print("ok   local:high answered as", headers.get("x-model-resolved"))
assert call("GET", "/admin/v1/status", key)[0] == 401, "the client key opens the management API"
assert call("GET", "/v1/models", admin)[0] == 401, "the admin password works as a client key"
status, found, _ = call("GET", "/admin/v1/local/models", admin)
assert status == 200 and found["memory_mb"], found
print("ok   the engine's table:", [(m["id"], m["state"], m["fits"]) for m in found["models"]], found["memory_mb"], "MB")
status, found, _ = call("POST", f"/admin/v1/models/local:{model}/check", admin)
assert status == 200 and found["ok"], found
print("ok   check:", found)
status, found, _ = call("GET", "/admin/v1/subscriptions", admin)
assert status == 200, found
for backend in found["subscriptions"]:
    print("     subscription:", json.dumps(backend))
    assert backend["signed_in"] is False, backend
status, found, _ = call("POST", "/v1/chat/completions", key, {"model": "codex:default", "messages": [{"role": "user", "content": "x"}]})
assert status == 503 and found["error"]["code"] == "not_signed_in", found
request = urllib.request.Request("https://gateway:9445/ui/")
with opener.open(request, timeout=30) as answer:
    assert "default-src 'none'" in answer.headers["Content-Security-Policy"], dict(answer.headers)
print("ok   page served with its policy; nothing signed in is offered")
PY
client /w/api.py "$KEY" "$ADMIN" "$MODEL" || fail "the API checks"

step "a key of its own for a client, made and switched off by the adapter's actions"
cat > "$WORK/clients.py" <<'PY'
import json, ssl, sys, urllib.error, urllib.request
phase, key, admin, model = sys.argv[1:5]
context = ssl.create_default_context(cafile="/w/ca.pem")
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context))
def call(method, path, token, body=None):
    request = urllib.request.Request("https://gateway:9445" + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"authorization": f"Bearer {token}", "content-type": "application/json"})
    try:
        with opener.open(request, timeout=120) as answer:
            return answer.status, json.loads(answer.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")
chat = {"model": f"local:{model}", "messages": [{"role": "user", "content": "Say OK."}], "max_tokens": 8}
if phase == "use":
    assert call("GET", "/v1/models", key)[0] == 200
    assert call("POST", "/v1/chat/completions", key, chat)[0] == 200
    for method, path in (("GET", "/admin/v1/status"), ("GET", "/admin/v1/clients"), ("GET", "/admin/v1/subscriptions"),
                         ("POST", "/admin/v1/connections"), ("DELETE", "/admin/v1/clients/ci-app")):
        status, found = call(method, path, key, {} if method == "POST" else None)
        assert status == 401 and found["error"]["code"] == "invalid_admin_password", (method, path, status, found)
    print("ok   the client key answers on the model API and opens nothing of the management API")
elif phase == "scope":  # key: the key made with --scope local; sys.argv[5]: the one made with --scope cloud
    wide = sys.argv[5]
    status, found = call("GET", "/v1/models?scope=cloud", key)
    assert status == 200 and found["scope"] == "local", (status, found)
    assert call("POST", "/v1/chat/completions", key, chat)[0] == 200, "a local model is refused to a local key"
    for other in ("cloudci:claude-ci", "codex:default"):
        status, found = call("POST", "/v1/chat/completions", key, {**chat, "model": other})
        assert status == 403 and found["error"]["code"] == "model_not_allowed", (other, status, found)
    status, found = call("POST", "/v1/chat/completions", wide, {**chat, "model": "cloudci:claude-ci"})
    assert found.get("error", {}).get("code") != "model_not_allowed", (status, found)  # the provider's own answer, not ours
    print("ok   a key made with --scope local is refused a cloud and a subscription model; the cloud key is not")
else:
    status, found = call("GET", "/v1/models", key)
    assert status == 401 and found["error"]["code"] == "invalid_api_key", (status, found)
    assert call("GET", "/v1/models", sys.argv[5])[0] == 200, "the shared key stopped working"
    print("ok   the switched-off key is refused at once; the shared key still works")
PY
"$RUNTIME" exec $P-gateway gateway client-key-add ci-app > "$WORK/app-key.txt" 2> "$WORK/app-key.err" || fail "client-key-add: $(cat "$WORK/app-key.err")"
[ "$(wc -l < "$WORK/app-key.txt")" = 1 ] || fail "client-key-add prints more than the key"
APP_KEY=$(head -n 1 "$WORK/app-key.txt")
case "$APP_KEY" in gwk_?*) ;; *) fail "the first line of client-key-add is not a key" ;; esac
"$RUNTIME" exec $P-gateway gateway client-key-add ci-app > /dev/null 2>&1 && fail "a second key was made for one name"
"$RUNTIME" exec $P-gateway gateway client-keys | grep -q '"name": "ci-app"' || fail "client-keys does not list ci-app"
"$RUNTIME" exec $P-gateway gateway client-keys | grep -q -- "$APP_KEY" && fail "client-keys shows the key"
client /w/clients.py use "$APP_KEY" "$ADMIN" "$MODEL" || fail "the client key checks"
"$RUNTIME" exec $P-gateway gateway client-key-revoke ci-app | grep -q '"revoked": true' || fail "client-key-revoke"
"$RUNTIME" exec $P-gateway gateway client-key-revoke ci-app | grep -q '"revoked": false' || fail "revoking twice is an error"
client /w/clients.py revoked "$APP_KEY" "$ADMIN" "$MODEL" "$KEY" || fail "the switched-off key is still accepted"
"$RUNTIME" logs $P-gateway 2>&1 | grep -q -- "$APP_KEY" && fail "the client key is in the gateway's log"
# The scope, as OpsTend passes it: before the name, the name last, `--` allowed.
for bad in everywhere "" LOCAL "local,cloud"; do
  "$RUNTIME" exec $P-gateway gateway client-key-add --scope "$bad" ci-bad > "$WORK/bad.txt" 2>/dev/null && fail "client-key-add took --scope '$bad'"
  grep -q '^gwk_' "$WORK/bad.txt" && fail "a key was printed for --scope '$bad'"
done
"$RUNTIME" exec $P-gateway gateway client-keys | grep -q '"name": "ci-bad"' && fail "a key was made for a refused scope"
"$RUNTIME" exec $P-gateway gateway client-key-add --scope local -- ci-local > "$WORK/local-key.txt" || fail "client-key-add --scope local"
"$RUNTIME" exec $P-gateway gateway client-key-add --scope cloud ci-cloud > "$WORK/cloud-key.txt" || fail "client-key-add --scope cloud"
for f in local-key cloud-key; do
  [ "$(wc -l < "$WORK/$f.txt")" = 1 ] || fail "$f: more than the key on the output"
  case "$(head -n 1 "$WORK/$f.txt")" in gwk_?*) ;; *) fail "$f: the first line is not a key" ;; esac
done
LOCAL_KEY=$(head -n 1 "$WORK/local-key.txt"); CLOUD_KEY=$(head -n 1 "$WORK/cloud-key.txt")
"$RUNTIME" exec $P-gateway python3 -c '
import json, ssl, sys, urllib.request
context = ssl.create_default_context(cafile="/data/state/tls/ca.crt"); context.check_hostname = False
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context))
request = urllib.request.Request("https://127.0.0.1:9445/admin/v1/connections", method="POST",
    data=json.dumps({"id": "cloudci", "preset": "anthropic", "api_key": "sk-ci-not-a-real-key-0000", "models": ["claude-ci"]}).encode(),
    headers={"authorization": "Bearer " + sys.argv[1], "content-type": "application/json"})
print("ok   a cloud connection with a key that is not real:", opener.open(request, timeout=30).status)' "$ADMIN" || fail "the cloud connection could not be added"
client /w/clients.py scope "$LOCAL_KEY" "$ADMIN" "$MODEL" "$CLOUD_KEY" || fail "the scope checks"
"$RUNTIME" exec $P-gateway python3 -c '
import ssl, sys, urllib.request
context = ssl.create_default_context(cafile="/data/state/tls/ca.crt"); context.check_hostname = False
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context))
request = urllib.request.Request("https://127.0.0.1:9445/admin/v1/connections/cloudci", method="DELETE",
    headers={"authorization": "Bearer " + sys.argv[1]})
print("ok   the cloud connection is removed again:", opener.open(request, timeout=30).status)' "$ADMIN" || fail "the cloud connection could not be removed"
"$RUNTIME" exec $P-gateway gateway client-key-revoke ci-local > /dev/null || fail "revoke ci-local"
"$RUNTIME" exec $P-gateway gateway client-key-revoke ci-cloud > /dev/null || fail "revoke ci-cloud"
"$RUNTIME" logs $P-gateway 2>&1 | grep -q -e "$LOCAL_KEY" -e "$CLOUD_KEY" && fail "a client key is in the gateway's log"
echo "ok"

step "model files are checked: a pickle is refused, a GGUF file of Hugging Face is pinned, checked and offered"
cat > "$WORK/hub.py" <<'PY'
import json, ssl, sys, time, urllib.error, urllib.request
admin, wanted = sys.argv[1], json.load(open("/w/model-b.json"))["models"][0]["model"]
context = ssl.create_default_context(cafile="/w/ca.pem")
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context))
def call(method, path, body=None):
    request = urllib.request.Request("https://gateway:9445/admin/v1" + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"authorization": f"Bearer {admin}", "content-type": "application/json"})
    try:
        with opener.open(request, timeout=120) as answer:
            return answer.status, json.loads(answer.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")
    except OSError as exc:  # the engine restarts to offer a new model
        return 0, {"error": str(exc)}
status, found = call("GET", "/local/models")
mine = [m for m in found["models"] if m["offered"]]
assert mine and all(m["checks"]["result"] == "passed" for m in mine), mine
print("ok   the table's model was checked before use:", json.dumps(mine[0]["checks"])[:400])
repository, revision, file = "bartowski/SmolLM2-135M-Instruct-GGUF", wanted["url"].split("/")[-2], wanted["url"].split("/")[-1]
status, found = call("POST", "/local/models", {"repository": repository, "revision": revision, "file": "pytorch_model.bin", "template": "chatml"})
assert status == 400 and "only GGUF" in found["error"]["message"], (status, found)
print("ok   a pickle file is refused:", found["error"]["message"])
status, found = call("POST", "/local/models", {"repository": repository, "revision": revision, "file": file, "template": "chatml", "id": "smollm2-hub"})
assert status == 200 and found["pinned"] == {"revision": revision, "sha256": wanted["sha256"], "size": wanted["size"]}, (status, found)
print("ok   pinned from the Hub's API:", found["pinned"])
end = time.monotonic() + 600
while time.monotonic() < end:
    status, found = call("GET", "/local/models")
    entry = next((m for m in found.get("models", []) if m["id"] == "local:smollm2-hub"), None)
    if entry and entry["offered"] and entry.get("state") not in (None, "not offered"):
        break
    assert "local:smollm2-hub" not in found.get("refused", {}), found["refused"]
    time.sleep(5)
assert entry and entry["checks"]["result"] == "passed", (status, found)
print("ok   downloaded, checked and offered:", json.dumps(entry["checks"])[:600])
status, found = call("DELETE", "/local/models/local:smollm2-hub")
assert status == 200, found
end = time.monotonic() + 300
while time.monotonic() < end:  # the engine restarts once more, without it
    status, found = call("GET", "/local/models")
    states = {m["id"]: m.get("state") for m in found.get("models", [])} if status == 200 else {}
    if mine[0]["id"] in states and states[mine[0]["id"]] != "not offered" and states.get("local:smollm2-hub") in (None, "not offered"):
        break
    time.sleep(5)
else:
    raise SystemExit(f"FAIL the engine did not come back without the model: {status} {found}")
print("ok   removed again")
PY
cp "$HERE/tests/ci/model-b.json" "$WORK/model-b.json"
client /w/hub.py "$ADMIN" || fail "the model file checks"

step "a one-off action beside the running gateway, as OpsTend runs one"
ONEOFF=(--rm --network "$P-sealed" --volumes-from "$P-gateway" --read-only --cap-drop=ALL
        -e GATEWAY_API_KEY="$KEY" -e GATEWAY_ADMIN_PASSWORD="$ADMIN" -e GATEWAY_SECRET_KEY="$SEAL"
        -e GATEWAY_ENGINE_URL=https://engine:9444 -e GATEWAY_ENGINE_KEY="$ENGINE_KEY" -e GATEWAY_NAMES=gateway)
[ "$RUNTIME" = podman ] && ONEOFF+=("--userns=container:$P-gateway")
"$RUNTIME" run "${ONEOFF[@]}" "$GATEWAY" sign-in-status > "$WORK/status.json" || fail "sign-in-status"
cat "$WORK/status.json"; echo
"$RUNTIME" run "${ONEOFF[@]}" "$GATEWAY" connection | field url | grep -qx https://gateway:9445/v1 || fail "connection from a one-off"
echo "ok"

step "the tools in the image: versions, Codex's sandbox, and Google's CLI from its pinned release"
"$RUNTIME" exec $P-gateway /opt/gateway/codex --version
"$RUNTIME" exec $P-gateway /opt/gateway/ollama --version 2>&1 | tail -1
"$RUNTIME" exec $P-gateway python3 -c 'import json; print({k: v["release"] for k, v in json.load(open("/opt/gateway/tools.json")).items()})'
if "$RUNTIME" exec -e CODEX_HOME=/tmp/codex-probe $P-gateway sh -c 'mkdir -p /tmp/codex-probe && cd /tmp && /opt/gateway/codex sandbox linux -- true' > "$WORK/sandbox" 2>&1; then
  echo "ok   Codex's sandbox (bubblewrap) works in this container"
else
  echo "note Codex's sandbox does not start in this container:"; sed 's/^/     /' "$WORK/sandbox" | tail -5
fi
"$RUNTIME" exec $P-gateway python3 -c '
import sys; sys.path.insert(0, "/app")
import os
from gateway import settings, subscription
s = settings.load(dict(os.environ))
google = subscription.Google(s)
google.install()
print("ok   Antigravity CLI installed and checked:", google.binary, google.binary.stat().st_size, "bytes")' || fail "the Antigravity CLI could not be installed"
"$RUNTIME" exec $P-gateway sh -c 'ls -l /data/tools/*/ | head -5'

step "sealed in: the gateway has no direct way out, and the proxy refuses other hosts"
"$RUNTIME" exec $P-gateway python3 -c 'import urllib.request as u
try:
    u.build_opener(u.ProxyHandler({})).open("https://ollama.com/", timeout=8)
except OSError as e:
    print("ok   no direct connection:", type(e).__name__)
else:
    raise SystemExit("FAIL a direct connection out works")'
"$RUNTIME" exec $P-gateway python3 -c 'import urllib.request as u
try:
    u.urlopen("https://example.com/", timeout=15)
except OSError as e:
    print("ok   the proxy refuses another host:", e)
else:
    raise SystemExit("FAIL the proxy let another host through")'
"$RUNTIME" logs $P-gateway > "$WORK/log" 2>&1 || true
for s in "$KEY" "$ADMIN" "$SEAL" "$ENGINE_KEY"; do grep -q -- "$s" "$WORK/log" && fail "a secret is in the gateway's log"; done
echo "ok   no secret in the log"

step "the hosts the proxy was asked for, by client address"
ENGINE_IP=$("$RUNTIME" inspect -f "{{(index .NetworkSettings.Networks \"$P-sealed\").IPAddress}}" $P-engine)
GATEWAY_IP=$("$RUNTIME" inspect -f "{{(index .NetworkSettings.Networks \"$P-sealed\").IPAddress}}" $P-gateway)
"$RUNTIME" logs $P-egress 2>&1 | awk -v e="$ENGINE_IP" -v g="$GATEWAY_IP" '$7 ~ /:443$/ {
  who = ($3 == e) ? "engine " : (($3 == g) ? "gateway" : $3); print who, $4, $7}' | sort | uniq -c

printf '\nall gateway checks passed (%s)\n' "$RUNTIME"
