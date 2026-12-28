# OpsTend integration

OpsTend talks to this service as an OpenAI-compatible model server. There are two ways
to bring them together.

**What was tried:**

- A host installation connected by hand, with OpsTend 0.27 and Zorec using tools, on
  one machine.
- The adapter manifests: checked on every push against a copy of OpsTend's adapter
  schema ([adapter.schema.json](adapter.schema.json), from OpsTend 1.169.28), and the
  image is started in CI under rootless Podman with the options OpsTend gives a
  container ([scripts/ci-podman.sh](../../scripts/ci-podman.sh)).
- Installed, updated (image and adapter definition, each tried on a copy first) and
  reconfigured by a running OpsTend on lab nodes: the engine on a CPU with a small
  model, and the gateway without local models with a real ChatGPT account.
- The Vulkan container ran Qwen4 with separate embeddings and concurrent requests
  on a Radeon 8060S. [Hardware measurements](../../docs/measured.md#qwen4-35b-a3b-on-strix-halo).
- **Not tried: the gateway with the engine installed by OpsTend.**

## One program, seven variants

All seven manifests carry a `program` block with `id: inference`, so that OpsTend shows
one program, Inference, and lets the person choose a variant while installing (needs an
OpsTend with the adapter key `program`). The first variant by `order` that fits a host
is recommended.

| `order` | Variant | Manifest |
| --- | --- | --- |
| 10 | GPU (Vulkan) | `inference-gateway-vulkan.yaml` |
| 20 | CPU | `inference-gateway.yaml` |
| 30 | Gateway only (engines elsewhere) | `inference-gateway-remote.yaml` |
| 40 | Model server, GPU (no gateway) | `adapter-vulkan.yaml` |
| 50 | Model server, CPU (no gateway) | `adapter.yaml` |
| 60 | Engine only, GPU (`part`) | `inference-engine-vulkan.yaml` |
| 70 | Engine only, CPU (`part`) | `inference-engine.yaml` |

The model servers (40, 50) are complete services of their own, without the gateway's
subscriptions, cloud providers and person keys. The engines are components for people who
spread the program over hosts and are never recommended first.

## 1. As an application OpsTend installs

Two manifests, one application each:

| Manifest | Image | For |
| --- | --- | --- |
| [adapter.yaml](adapter.yaml) | `ghcr.io/grethel-labs/inference:VERSION` | CPU; amd64 and arm64 |
| [adapter-vulkan.yaml](adapter-vulkan.yaml) | `…:VERSION-vulkan` | a GPU passed in as a render node (AMD, Intel through Mesa) |

Each release of this repository carries both manifests with the image pinned by tag and
digest (`opstend-adapter.yaml`, `opstend-adapter-vulkan.yaml`).

What the manifest asks OpsTend for:

- **Settings:** `model` (an id from [the model table](../../models/table.json)), `names`
  (the address or name clients use; it goes into the certificate), optionally `context`,
  `malware_scan` (off or on, default off: ClamAV scans each downloaded model file, see
  [model-files.md](../../docs/model-files.md#clamav)), and a generated secret `api_key`.
- **Volumes:** `models` at `/data/models` (no backup: the files come back by download)
  and `state` at `/data/state` (backup: keys, certificate authority, certificate).
- **Network:** port 9444 on the LAN; outbound only through OpsTend's allowlist proxy to
  `huggingface.co` and `*.hf.co`, port 443, for model downloads, and to
  `database.clamav.net` for ClamAV's signatures, used only with `malware_scan` on. The
  model server itself is started without the proxy settings and cannot use it.
- **Container:** read-only root filesystem, user 10001, no capabilities needed.
- **GPU manifest only:** one device of kind `gpu`.

How the connection data reaches OpsTend:

| | From |
| --- | --- |
| Address | `https://<names>:9444/v1`: the `names` setting and the published port |
| API key | the secret `api_key` OpsTend generated. The service installs it at start as the key of client `opstend`; nothing has to be read back. |
| Certificate authority | the action **Show the connection data** (`inference connect --format json`) prints `ca_pem`. It stays the same through certificate renewals; it is part of the `state` volume and its backup. |
| Models | the same action: `models` with `id`, `context_tokens`, `tools`, `default` |

```json
{"api": "openai", "url": "https://192.0.2.10:9444/v1", "ca_pem": "-----BEGIN CERTIFICATE-----…",
 "models": [{"id": "qwen3.5-4b", "context_tokens": 32768, "tools": true, "default": true}]}
```

Alternatively OpsTend can bring its own certificate (`INFERENCE_TLS_CERT`,
`INFERENCE_TLS_KEY`); then no authority is made in the container.

Things OpsTend has to handle that the manifest cannot say:

- **The first start downloads the model before the port opens** (2.7 GB for
  `qwen3.5-4b`, 22.9 GB for `qwen3.6-35b-a3b`). `inference status` says `starting`
  meanwhile. A smoke test that waits about a minute fails on a slow line; the download
  resumes at the next start, or can be done beforehand with the one-off command
  `inference fetch`.
- **The health check and smoke test are TCP only**: the API speaks HTTPS with the
  installation's own authority, which a plain HTTP check cannot use. `inference health`
  inside the container is the real check (the default model answers).
- **Memory follows the model**, the manifest's `resources` do not: they fit the default
  model. The table has `needs.memory_mb` per model. With `malware_scan` on, add about
  1.5 GB: ClamAV holds its signatures while it scans, and the setting changes no limit.
- **`malware_scan` needs an image that has it.** The manifests in this folder name the
  last released image, which may be older; a release's own manifests name the image
  built with them.
- **A changed model is a restart** with the new setting. The manifests set
  `INFERENCE_GO_BACK=0`: a start that does not become healthy exits with code 1, so
  that OpsTend's own way back applies.
- **An upgrade is a new image tag** on the same volumes; going back is the previous tag.
- **A trial on a sealed copy loads no model.** The engine manifests declare it: the
  setting `INFERENCE_TRIAL` has `trial: "1"` and the `models` volume `trial: empty`, so
  OpsTend starts the copy with an empty model cache and the switch on. The copy then
  checks its configuration, table, certificate, health and model list, and its control
  API refuses every change (409). The fields need OpsTend with `trial` in its adapter
  schema; the gateways have no model cache and do not declare it.

### Qwen4 and multi-file models

The Vulkan manifests expose Qwen4 UD-Q4_K_XL with either the IQ4_NL or Q8_0 embedding
table. They also expose context, concurrency, KV quantization, placement, lazy
loading, loading mode and the memory budget. An empty setting uses the model's
catalog value. This release's model table and digest-pinned images are needed before
these manifests can be vendored into OpsTend. The existing job and rollback workflow
continues to require a healthy answer.

The Vulkan service has a 64 GiB container limit. For a selected model and starting
context, reserve the model's required RAM in OpsTend and include the gateway's share
if it runs beside the engine. See the [64 GiB example and measurement limits](../../docs/container.md#qwen4-on-128-gib-unified-memory).

## 1b. The AI gateway, as an application OpsTend installs

The gateway ([docs/gateway.md](../../docs/gateway.md)) puts local models, the owner's
subscriptions and cloud APIs behind one port. Three manifests:

| Manifest | Services |
| --- | --- |
| [inference-gateway.yaml](inference-gateway.yaml) | gateway (port 9445 on the LAN) and engine on the CPU (internal only) |
| [inference-gateway-vulkan.yaml](inference-gateway-vulkan.yaml) | the same with the Vulkan engine and a GPU |
| [inference-gateway-remote.yaml](inference-gateway-remote.yaml) | the gateway alone: subscriptions, cloud, and every engine of the fleet |
| [inference-engine.yaml](inference-engine.yaml), [inference-engine-vulkan.yaml](inference-engine-vulkan.yaml) | an engine alone, on the host that has the hardware; the gateway above is connected to it by OpsTend |

In the repository they name `:unreleased` images; a release carries them with both
images pinned by tag and digest (`opstend-inference-gateway*.yaml`).

- **Settings:** `names`, `local_model` (the engine's model at start; not called `model`,
  see below), `context`, `malware_scan` (the engine's ClamAV scan, as above),
  `default_scope`, `key_scope`, `subscriptions`, `person_rate` and `person_tokens_day`
  (limits of the public port, below), and four
  generated secrets: `api_key` (clients), `admin_password` (management page and API),
  `secret_key` (encrypts cloud keys), `engine_key` (between gateway and engine).
- **Public port:** the gateway declares a second port, 9447, `exposure: public` without a
  hostname (nothing is published by itself) and sets `GATEWAY_PUBLIC_PORT=9447`. It takes
  person keys only and serves local models only ([docs/gateway.md](../../docs/gateway.md#person-keys-and-the-public-port));
  OpsTend makes and switches off those keys through `/admin/v1/person-keys` and publishes the
  port on the entry (the entry speaks HTTPS to it, the gateway's own certificate). Still
  exactly one LAN port, 9445. Not tried with a running OpsTend.
- **Actions:** `connection` prints `{"api", "url", "ca_pem", "models"}` as above, with
  ids such as `local:qwen3.5-4b` and `codex:gpt-…`; while no model is ready (the engine
  still starts or downloads, nothing signed in) it still prints address and authority,
  with `models: []` and a `note` that says what to do; `sign-in-status`; `sign-in-codex`,
  `-gemini`, `-ollama`; `sign-out-…`; `client-key-add` and `client-key-revoke` (below).
  Gemini's sign-in needs a code typed back: on the management page at
  `https://ADDRESS:9445/ui/`.
- **Egress:** the allowlist in the manifest (Hugging Face, ClamAV's signatures when
  `malware_scan` is on, OpenAI's sign-in and ChatGPT,
  ollama.com, Google's sign-in and Gemini API hosts, GitHub's release download for
  Google's CLI, and the cloud presets). Each host is commented there.

**Keys for the applications that use the gateway.** An application whose adapter says
`uses: [{slot: ai-model}]` is given the gateway's address and a key of its own by OpsTend
(the variables `OPSTEND_AI_MODEL_URL`, `…_TOKEN`, `…_CA_FILE`). The key is made by the
gateway, through two actions that OpsTend runs in a one-off container beside it, with
the client's name as the last argument:

| Action | Command | Output |
| --- | --- | --- |
| `client-key-add` | `gateway client-key-add [--scope S] [--] NAME`; `S` is `local`, `subscription` or `cloud` (default: the setting `key_scope`), refused above it. Optional [limits](../../docs/gateway.md#limits-of-a-client-key): `--alias`, `--expires` or `--for`, `--tokens` | the key, alone, on the first line (`gwk_` and 43 characters); on a failure a JSON object with `error` and exit code 1 (2 for a name that is not 1 to 63 small letters, digits or `-`) |
| `client-key-revoke` | `gateway client-key-revoke NAME` | `{"name", "revoked"}`, exit code 0 also for a name without a key |

The key opens the model API only (`/v1/models`, `/v1/chat/completions`), up to the class
of the setting `key_scope`; it is kept by the gateway as a hash, compared in constant
time and refused from the next request after `client-key-revoke`, with no restart. OpsTend
checks that a key is still accepted with `GET /v1/models`. A second `client-key-add` for
a name that has a key fails with 409 (the first key cannot be shown again): OpsTend
makes a new name for a new key, and switches the old one off afterwards. Details and
what was tried: [docs/gateway.md](../../docs/gateway.md#client-keys). The engine
manifests (`adapter.yaml`) have no such actions: the engine's keys are read at its
start, not at once.

The gateway manifests also carry the actions `emergency-status`, `emergency-on` and
`emergency-off` of [the emergency path](../../docs/gateway.md#the-emergency-path).
Grants are made through the management API (`/admin/v1/emergency`), with the setting
`admin_password` that OpsTend generated; a gateway without the path answers 404 there.

**OpsTend uses explicit model ids** (`local:…`, `codex:…`): it chooses with what
`GET /v1/models?scope=cloud` and `GET /admin/v1/models` say per model (class, backend,
context, tools, loaded, size and memory, scores, flags). Aliases such as `local:high`
are for other clients. An id that is gone answers 404 `model_not_found`.

What OpsTend's model service (`model_service.py`, 0.36) meets here, checked against its
code but **not tried with a running OpsTend**:

- `contract()`: one LAN port (9445), every image by digest in a release's manifests, the
  key setting `api_key` generated, every other required setting with a default or
  generated. There is deliberately no setting named `model`: `connect()` would then
  refuse a model the gateway names `local:…`. Without it, `connect()` takes the model the
  `connection` action marks `default`.
- `connect()` asks `GET /v1/models` without a scope: it gets the `default_scope` (local
  by default). With `default_scope` `local` and no engine (the remote manifest) or before
  anything is signed in, the list is empty and `connect()` fails until a subscription is
  signed in or a cloud connection added.
- A request with tools to `codex:` or `gemini:` answers 400 with `tools_unsupported`
  and "tools" in the message: `_refuses_tools` in OpsTend's providers already matches it.
- A cloud connection to a host outside the manifest's allowlist needs that host added.

## 2. By hand, to a service that already runs

```sh
sudo bin/service connect --config /etc/inference.json --client opstend --format json
podman exec NAME inference connect --client opstend --format json        # container
```

This prints the object above with an `api_key` for the named client. In OpsTend:
**Settings → Zorec & AI → add a model source → "Model server in my network"**:
address = `url`, API key = `api_key`, certificate = `ca_pem`, model = a model's `id`,
context = its `context_tokens`. Zorec then calls OpsTend's tools through the model
(tried with OpsTend 0.27).

Measured through OpsTend with Qwen3.6-35B-A3B: answers after looking things up in
2.4–5.5 s; a change offered as a button that a person approves.

Found while connecting: with thinking on, the model spent OpsTend's short test reply
on thoughts and returned no text, and every answer took twice as long. The example
configuration therefore sets `reasoning: off` and offers a second entry with thinking;
the model table sets it off.

Behind a relay or proxy on another address: `listen.host` is the address the service
binds, `listen.allow_from` the relay, and `listen.names` the address clients use (it goes
into the certificate). Found in that setup and fixed: bound to one address, `apply` checked
itself on 127.0.0.1 and waited for ever; and GPU devices passed into a container can belong
to a group not called `render`.

Engine adapters and the adapters with a gateway and an engine accept the
`hub_catalog` setting. Enter approved Hugging Face repository references
separated by commas. Discovered revisions appear under **Local models** on the
gateway management page when the engine control API is available.
