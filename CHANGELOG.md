# Changelog

Versions follow [docs/releasing.md](docs/releasing.md). While the version is `0.x`, any
release may change the configuration, the commands or the container's interface.

## Unreleased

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
