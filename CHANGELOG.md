# Changelog

Releases are published by `.github/workflows/release.yml` on every merge to `main` that
calls for one; the notes of each [GitHub release](https://github.com/grethel-labs/inference/releases) are the changelog from
then on, written from the Conventional Commit titles of the merged pull requests
([rules](https://github.com/grethel-labs/.github/blob/main/actions/README.md)). This file
keeps the history before that.

Versions follow [docs/releasing.md](docs/releasing.md). From 1.0.0 on, what
[docs/interfaces.md](docs/interfaces.md) names stays compatible within a major version;
a deprecation is listed under **Deprecated**, a removal (only in a major version) under
**Removed**. Before 1.0.0, any release could change the configuration, the commands or
the container's interface.

## Unreleased

## 1.5.0 (2026-12-11)

- Pin llama.cpp b13146 for Qwen4 and add Qwen4 35B-A3B catalog variants with external
  IQ4_NL or Q8_0 embedding tables.
- Verify and load pinned multi-file GGUF sets. Add structured embedding and tensor
  placement, lazy loading, memory estimates and a container admission budget.
- Expose the settings through the Vulkan OpsTend adapters and the engine control API.

## 1.4.1 (2026-12-11)

- Recognize reviewed Qwen4 false positives for the exact artifact and rule digests
  after a complete scan. Keep the findings and review link in the result.

## 1.4.0 (2026-12-11)

- Verify explicitly selected pinned Hugging Face artifacts in quarantine with
  administrator-approved whole-file YARA-X rules, recording per-artifact
  coverage and reusing compatible scan evidence.

## 1.3.0 (2026-12-11)

- Discover pinned GGUF inventories for approved Hugging Face repositories and
  show their metadata and pending admission in the engine control API and gateway.
- Refresh remote model listings periodically and on demand. Retain the last
  successful listing during provider failures with a visible stale status and
  identify public listings whose account access is unconfirmed.
- Verified live Hugging Face metadata over the authenticated engine control API
  and the remote catalogue against a signed-in Codex CLI. Per-account Ollama
  Cloud verification and installation of discovered multi-artifact revisions
  remain pending.

## 1.2.1 (2026-12-10)

- Reach separately wired engines through the gateway's configured HTTP proxy, so
  OpsTend's isolated gateway can connect to an engine on another node. TLS still
  verifies the engine's own authority over the proxy tunnel.

## 1.2.0 (2026-12-10)

- **Engines as services of their own:** the manifests `inference-engine` and
  `inference-engine-vulkan` (`provides: [ai-engine]`), `inference client-key-add` and
  `client-key-revoke` for the engine, and a gateway that serves from every engine it is
  given, naming it in `x-engine`. Needs an OpsTend that knows the `ai-engine` slot.
- **The emergency path of the gateway** (off by default): while the engine is down by the
  gateway's own checks, requests that a client with a grant marks `X-Data-Class:
  shareable` may be answered by providers approved for it, along a fixed chain, text
  only, through the proxy, within budgets; answers say `X-Fallback: emergency`. New
  routes under `/admin/v1/emergency`, `gateway emergency-*` commands, the adapter actions
  `emergency-status`, `emergency-on` and `emergency-off` in the three gateway manifests, `emergency` and `features` in the status, new error
  codes. [docs/gateway.md](docs/gateway.md#the-emergency-path). Tried with stand-ins
  only. Nothing existing changes without a grant.

## 1.1.0 (2026-12-07)

A minor release: it adds to the interface in docs/interfaces.md and changes nothing that was
there. The gateway's shared key, its routes and its commands work as in 1.0.0.

- **Client keys for the gateway.** Besides the shared key (`api_key`), every client can have
  a key of its own: named, made by the gateway and shown once, kept only as a salted slow hash
  (`state/clients.json`, PBKDF2-HMAC-SHA256 with a salt derived from `secret_key`), compared in constant time, switched off by the next request
  with no restart, and good for the model API only, up to its scope (never farther
  than `key_scope`). New: `GET`/`POST /admin/v1/clients`, `DELETE /admin/v1/clients/{name}`,
  the commands `gateway client-key-add [--scope S] NAME`, `client-key-revoke NAME` and
  `client-keys`, and the adapter actions `client-key-add` and `client-key-revoke` in the
  three gateway manifests, which OpsTend runs to give an application that `uses` the
  AI model service a key of its own ([docs/gateway.md](docs/gateway.md#client-keys)). New
  error codes `client_exists`, `invalid_name`, `too_many_clients`. Nothing existing
  changes; the shared key works as before. Tried with stand-ins in
  `tests/test_client_keys.py`, not with a running OpsTend or on a lab node. Not built:
  limits of rate or budget per client.
- The logo is redrawn to the rule set of the Grethel Labs service marks
  (`assets/brand/`, [docs/branding.md](docs/branding.md)). The README is shorter and
  has diagrams drawn by excaliplant from `docs/diagrams/*.puml`;
  `scripts/render-diagrams.sh` renders them and `tests/test_diagrams.py` checks that
  they match their sources. The measurements moved to [docs/measured.md](docs/measured.md),
  the full feature list to [docs/architecture.md](docs/architecture.md#in-detail) and
  "Adding a model" to [docs/operations.md](docs/operations.md#adding-a-model).

## 1.0.0 (2026-12-05)

The first stable release: the code of 0.3.0 and one fix, after 0.3.0 was tried on
nodes run by OpsTend. From here on the interface in [docs/interfaces.md](docs/interfaces.md)
is stable within 1.x (`tests/contract.json` pins it); nothing in it changed since 0.3.0.

- **ClamAV at a start without signatures** asks the mirror again five minutes after a
  failure instead of an hour, so a service whose way out was just widened can scan soon
  after its restart. With signatures, and between starts, the hour stands.
- The images are released as full releases, no longer as pre-releases.

Tried on nodes run by OpsTend, with 0.3.0:
- the engine (`opstend-adapter.yaml`) installed by OpsTend, on a CPU with a small model;
  updated by OpsTend from 0.1.0 to 0.3.0 after a try on a copy of its data; a setting
  changed the same way; its adapter definition updated from 0.1.0 to 0.3.0; the API
  refusing a missing or wrong key, answering, streaming, metrics only with a key; ClamAV
  fetching its signatures through the application's own proxy, other hosts refused;
- the gateway without local models (`opstend-inference-gateway-remote.yaml`) installed
  by OpsTend, answering through Codex with a real ChatGPT account (0.2.0), and updated
  by OpsTend to 0.3.0.

Not tried: the gateway with the engine installed by OpsTend, a GPU in a container, and
Gemini, signed-in Ollama or cloud providers with real accounts.

## 0.3.0 (2026-12-04)

The release before 1.0.0: what 1.0.0 is to keep stable is written down and pinned. No
setting, command, route or variable was removed or renamed.

- **Optional ClamAV scan of model files**, off by default (`INFERENCE_MALWARE_SCAN=on`
  in a container, `"malware_scan": "on"` on a host, the setting `malware_scan` in the
  OpsTend adapters with an engine; [docs/model-files.md](docs/model-files.md#clamav)).
  After the other checks, in quarantine, clamscan scans every file it can read whole; a
  finding refuses and deletes the file and is recorded and shown. Files over 2147483645
  bytes (libclamav's limit) are recorded as "not scanned by ClamAV", never as clean.
  Without signatures or without clamscan, downloads it would scan are refused with the
  reason. The image carries ClamAV 1.4.6 from Debian 13 (pinned version and SHA-256 in
  `container/clamav.json`); freshclam fetches the signatures from `database.clamav.net`
  into `/data/state/clamav/` at start and daily (the adapters allow that host). The
  control API, `status` and the gateway's management page show whether the scan is on,
  the signatures' age and each file's result. Needs about 1.2 GB more memory while it
  scans; no limit is changed by the setting. On a host the distribution's packages and
  its clamav-freshclam service are used, and clamscan runs as the user `clamav`.
- **Interfaces and compatibility** ([docs/interfaces.md](docs/interfaces.md)): every
  API, command, setting, variable and adapter setting with the standard it follows, the
  gateway's error codes, what is stable for versions 1.0.0 and later and how a
  deprecation is announced. `tests/contract.json` pins all of it; a check fails when a
  pinned name goes away or a new one is not added on purpose.
- The gateway: every route of its OpenAPI document is tried in the checks without a
  credential and with each wrong one. Error messages say what to do (busy, time limit,
  wrong password, no engine, the page's missing header). `GATEWAY_BACKENDS` may be
  empty, as documented: no subscription backend at all; before, an empty value was
  refused. `GATEWAY_PORT`, `GATEWAY_HOST` and `GATEWAY_DATA` are documented.
- The gateway shows a sign-in address only if it is `https://`; the management page
  makes a link of nothing else.
- Downloads stop at the pinned size: a server that sends more is cut off and the file
  refused, before the disk fills up.
- The engine's control API reads at most 64 KiB of a request and refuses a missing or
  malformed length; its 401 says which key it wants.
- CodeQL analyses the Python, the management page and the workflows on every change.
- The OpsTend adapter manifests in the repository name the 0.2.0 images, so the checks
  try the move from 0.2.0.

## 0.2.0 (2026-12-04)

- **Gateway** (`ghcr.io/grethel-labs/inference-gateway`, [docs/gateway.md](docs/gateway.md)):
  one OpenAI-compatible API on port 9445 for local models (the engine), subscriptions
  (Codex, Gemini through Google's Antigravity CLI, Ollama) and cloud APIs with a key;
  `GET /v1/models?scope=`, aliases such as `local:high` with scores, an admin API with
  an OpenAPI document and a management page at `/ui/`. OpsTend adapters
  `inference-gateway.yaml`, `-vulkan.yaml` and `-remote.yaml`. Not tried with real
  subscription or cloud accounts.
- **Model files are checked before the engine reads them**
  ([docs/model-files.md](docs/model-files.md)): only GGUF; the header by range requests
  before the download; the whole file in quarantine; refusals recorded and shown.
- **Every model names a reviewed chat template** (`template`, from [templates/](templates/index.json));
  the engine never uses the template inside a file. Configurations without one are
  refused: add `"template"` to each model.
- The engine has a control API (`INFERENCE_CONTROL_PORT`) for the gateway: the model
  table, downloads with progress, GGUF files of Hugging Face pinned through its API.

- `health` and `bench` wait up to half an hour for a chat answer instead of ten minutes:
  a long prompt on a CPU takes minutes.
- The checks try the move from the released image to the image being built and back, on
  the same data volumes. The OpsTend adapter manifests name the released images by digest.

## 0.1.0 (2026-12-03)

First pre-release.

- **Host installer** (`bin/service`): llama.cpp's server in router mode with model
  presets, pinned and checked downloads, TLS, a key per client, a systemd sandbox and
  an nftables fence, `health`, `bench`, and `connect` for OpsTend. Tested on one AMD
  Strix Halo machine with Vulkan (llama.cpp b12835).
- **Container image** `ghcr.io/grethel-labs/inference:0.1.0` (CPU) and `:0.1.0-vulkan`,
  for amd64 and arm64: Debian 13 with llama.cpp v1.0.0 (b12359) from the upstream
  release archive, checked against its SHA-256. Not root, read-only root filesystem,
  data below `/data`. Configured by environment or by the host installer's
  configuration file. Tried in CI on a CPU; no GPU was tried in a container.
- **Model table** (`models/table.json`): models with repository, revision, size,
  SHA-256, licence, context and memory need; the container takes ids from it.
- **`upgrade`**: a changed engine, model or option is downloaded and checked first, then
  switched to, and the previous configuration is put back if the new one is not healthy.
  In a container the same happens at start for models and options.
- **Certificate authority**: each installation has its own; it signs a server
  certificate that is renewed by itself 60 days before it ends, so clients keep one
  `ca_pem`. An installation from before keeps its self-signed certificate until that is
  due; clients then need the new `ca_pem` once.
- **`backup` and `restore`** of keys and certificates.
- **Fence**: the model children's loopback ports, which have no key, can now be reached
  only by the service itself and root.
- llama.cpp's `/metrics` is on, behind the key.
- **OpsTend adapter manifests** for both images, checked against OpsTend 0.36.0's schema.
- Releases: images signed with Sigstore, with a CycloneDX SBOM and build provenance.
