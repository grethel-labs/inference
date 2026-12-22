# The container image

`ghcr.io/grethel-labs/inference:VERSION` (CPU) and `:VERSION-vulkan` (Vulkan), each for
amd64 and arm64. Built by [release.yml](../.github/workflows/release.yml) from
[container/Dockerfile](../container/Dockerfile): Debian 13, llama.cpp's official release
archive (the build and its SHA-256 are in [container/engine.json](../container/engine.json)),
and this repository's Python. The same code as the host installer checks the archive.

**Tried in CI** (every push): both images on amd64 and arm64 runners, on a CPU, with
Qwen3 0.6B and SmolLM2 135M. CI exercises Vulkan through Mesa's software renderer.
The Radeon 8060S also ran the Vulkan container with Qwen4 and concurrent prompts.
[Hardware measurements](measured.md#qwen4-35b-a3b-on-strix-halo).

## What the container expects

| | |
| --- | --- |
| User | 10001, not root. No capabilities needed (`--cap-drop=ALL`). |
| Root filesystem | read-only (`--read-only`), with a writable `/tmp` (a tmpfs; 64 MB is enough) |
| Data | one volume at `/data`, or two: `/data/models` (large, comes back by downloading) and `/data/state` (keys, authority, certificate, the last healthy configuration: back this up) |
| Port | 9444 (HTTPS) |
| Outbound | only while models are downloaded, to the hosts below |
| GPU (Vulkan image) | the render node, e.g. `--device /dev/dri/renderD128`, and membership in its group |

A volume must be writable by user 10001. Named volumes of Podman and Docker are (they take
the owner from the image); a bind-mounted folder must be given to 10001 first.

## Configuration

Either a model from the table, by environment:

| Variable | Meaning |
| --- | --- |
| `INFERENCE_MODELS` | ids from [the model table](../models/table.json), separated by commas. The first is loaded at start; the others when a client asks for them. Once a model was made active through the control API (`state/active.json`), that one is loaded instead and this is only the first choice of a new installation. |
| `INFERENCE_CONTEXT` | context window in tokens, for all of them; default: the table's value |
| `INFERENCE_MODELS_MAX` | how many models stay loaded at once (default 1) |
| `INFERENCE_THREADS` | CPU threads (default: llama.cpp decides) |

or the same JSON file the host installer takes, mounted at `/config/inference.json` (or
named by `INFERENCE_CONFIG`). In a container its `engine` is ignored (the engine is the
image's), `listen` may be left out, and `listen.allow_from` is not enforced: who can
reach the container is the runtime's decision.

For both:

| Variable | Meaning |
| --- | --- |
| `INFERENCE_NAMES` | names and addresses clients use, for the certificate (commas). Default: `localhost`. |
| `INFERENCE_API_KEY` or `INFERENCE_API_KEY_FILE` | a key made elsewhere (32 to 256 characters), for the client named by `INFERENCE_CLIENT` (default `client`). Lets an orchestrator install without reading anything back. A changed value replaces that client's key at the next start. |
| `INFERENCE_TLS_CERT`, `INFERENCE_TLS_KEY` (or `…_FILE`) | a certificate and key from elsewhere, as PEM. Then no authority is made here, and renewing is the provider's job. |
| `INFERENCE_PORT`, `INFERENCE_HOST` | where it listens (9444, `0.0.0.0`) |
| `INFERENCE_GO_BACK` | `1` (default): if a changed configuration does not come up healthy, run the last one that did. `0`: fail instead; for orchestrators that go back themselves. |
| `INFERENCE_PRUNE` | `1`: after a healthy start, delete model files the configuration no longer names (default `0`) |
| `INFERENCE_TRIAL` | `1`: a trial of a copy; checks configuration, table, certificate and API, loads and downloads no model and changes nothing ([interfaces](interfaces.md#environment-variables)). Default `0`. |
| `INFERENCE_START_SECONDS` | how long the default model may take to load and answer (default 1800) |
| `INFERENCE_VULKAN_DEVICES` | Vulkan device numbers for llama.cpp, e.g. `0`. Default: every GPU it finds; a software renderer only when named here. |
| `INFERENCE_HUB_CATALOG` | Comma-separated approved Hugging Face repository references, e.g. `Qwen/Qwen2.5-0.5B-Instruct-GGUF` or `owner/repo@tag`. Up to ten. The control API displays the latest pinned GGUF inventory for each candidate and retains stale metadata during a registry outage. Defaults to empty. |
| `INFERENCE_HUB_RULESET` | Path to an approved YARA-X rules manifest next to `rules.yar`. Enables the engine's on-demand verification of approved model artifacts while they remain in quarantine. See [model-files.md](model-files.md#registry-candidates). |
| `INFERENCE_PARALLEL` | Maximum concurrent requests per model (1–512). The model's table value applies when empty. |
| `INFERENCE_CACHE_TYPE` | Key and value cache quantization for catalog models. Values include `f16`, `bf16`, `q8_0` and `q4_0`. Use a mounted configuration for independent cache types. |
| `INFERENCE_EMBEDDING_PLACEMENT` | `auto` lets the engine choose, or `cpu` places the embedding table in system memory. |
| `INFERENCE_EMBEDDING_LAZY` | `on`, `auto` or `off`. `on` requires CPU placement and mmap. |
| `INFERENCE_EMBEDDING_LOAD_MODE` | Loading mode for models with embedding settings. `mmap` supplies file-backed weights. See [interfaces](interfaces.md#configuration-file-of-a-host) for all modes. |
| `INFERENCE_MEMORY_BUDGET_MIB` | Admission budget in MiB. The service rejects a set that exceeds its estimate. |
| `INFERENCE_UNIFIED_MEMORY` | Set to `1` when CPU and GPU share physical memory. A shared physical estimate counts each allocation once. |
| `INFERENCE_MALWARE_SCAN` | `on`: ClamAV scans every model file it can read whole (up to 2147483645 bytes), last, in quarantine; a finding refuses the file. `off` (default). Its signatures come from `database.clamav.net` through the proxy into `/data/state/clamav/`, at start and daily; without them, downloads it would scan are refused. Needs about 1.2 GB more memory during a scan. In a mounted configuration: `"malware_scan": "on"`; the variable, when set, decides. See [model-files.md](model-files.md#clamav). |
| `INFERENCE_CONTROL_PORT` | a second HTTPS port (e.g. 9446) for the gateway's control API, with the same certificate and the client's key: the model table, downloads with progress and the checks of each file, GGUF files of Hugging Face, removal. Off without it. Models added there are kept in `/data/state` (`added.json`, `custom.json`); an entry posted again with the same files and new options replaces its copy in `custom.json` and takes effect at the next switch (see [interfaces](interfaces.md#full-entries-and-the-active-model)). |

Nothing else from the environment reaches llama.cpp: it is started with a fixed, short
environment, so `LLAMA_ARG_…` variables and proxy settings do not apply to it.

### Qwen4 on 128 GiB unified memory

Use the Vulkan image with a Radeon render device. The catalog settings below select
UD-Q4_K_XL model weights, an IQ4_NL embedding table on the CPU and Q8_0 KV cache.

```dotenv
INFERENCE_MODELS=qwen4-35b-a3b
INFERENCE_CONTEXT=1048576
INFERENCE_PARALLEL=4
INFERENCE_CACHE_TYPE=q8_0
INFERENCE_EMBEDDING_PLACEMENT=cpu
INFERENCE_EMBEDDING_LAZY=on
INFERENCE_EMBEDDING_LOAD_MODE=mmap
INFERENCE_MEMORY_BUDGET_MIB=65536
INFERENCE_UNIFIED_MEMORY=1
```

With a fixed KV cache partition, four slots get 262,144 tokens each. Set
`INFERENCE_PARALLEL=1` for one 1,048,576-token slot. Prompt and output both count
against the context. The catalog disables saved prompt caches and recurrent checkpoints
for these variants so they do not consume additional memory during repeated requests.
A mounted configuration can also set `options.kv-unified` for
a shared KV pool. Model and embedding quantization are selected by model ID, or by
the individually pinned files in a mounted configuration.

The estimate reports main weights, embedding bytes, CPU and GPU weights where
placement is known, unassigned weights, and file-backed bytes. They are overlapping
views of the same model data. The Qwen4 total adds one copy of each weight set, the
attention and indexer cache, recurrent state, allowances for compute buffers and
runtime overhead. It includes the full embedding table so that demand paging
cannot make the estimate artificially low. Other architectures currently have
weight-based admission and may omit runtime estimates. The cgroup observation
includes charged page cache. Vulkan driver allocations may need separate device
telemetry.

The budget is checked before starting the engine. Set the container's runtime
memory limit to cap Linux cgroup memory. amdgpu allocations can appear outside that
counter, so compare device telemetry and host available memory on UMA. Vulkan buffer
and quantized cache support depend on the driver and build. The Strix Halo test
allocated both context configurations within the 64 GiB budget and used prompts up
to 65,536 tokens per request. [Measurements](measured.md#qwen4-35b-a3b-on-strix-halo).

## What happens at start

1. The configuration is checked. Invalid: exit code 2, nothing is touched.
2. Model files are checked ([model-files.md](model-files.md)): a missing one is read in
   part by range requests, then downloaded into `/data/models/.quarantine/` (resuming a
   partial file), checked whole there, and only then moved to
   `/data/models/<sha256>.gguf`. A file that fails is deleted and the reason recorded
   (`/data/models/.screening.json`). With `INFERENCE_MALWARE_SCAN=on`, freshclam first
   updates ClamAV's signatures and ClamAV scans each file last, still in quarantine. The reviewed chat templates of the models are
   copied to `/data/state/templates/`; the engine uses them, never a file's own.
3. On the first start: the service's own key, the given key if there is one, a
   certificate authority and a server certificate for `INFERENCE_NAMES`. On later starts:
   a server certificate with less than 60 days left is renewed (also checked every 12
   hours while running). The authority stays, so clients keep working.
4. llama.cpp's server starts with the same fixed arguments as on a host.
5. The default model must answer a short request. If it does: the configuration is
   remembered as the last healthy one. If not: see "Changing models and upgrading" in
   [operations.md](operations.md).

`podman exec NAME inference status` shows how the last start went. While a model
downloads, the port is closed and `status` says `starting`.

## Commands

Inside the running container (`podman exec NAME inference …`): `status`, `health`,
`bench`, `models`, `key --add NAME` / `--revoke NAME` / `--list`, `connect [--client NAME]`,
`certificate [--renew]`, `backup --to -`, `prune`. As a one-off container with the same
volumes and environment: `fetch` (download only), `connect`, `restore --from -`, `validate`.

`connect` prints address, authority and models, and a key only with `--client NAME`.

## Network: what the fence was on a host

On a host, nftables keeps the server process from connecting anywhere and lets only named
networks reach the port. In a container this program cannot do that. It does what is
left to it: llama.cpp is started with `--offline`, without proxy settings, with an empty
model cache in memory, and without its download-capable options. **Whether the server
process can connect out is decided by the container's network.** With a plain
`podman run` on the default network it can.

To seal it, give the container a network without a route out and a proxy that allows
only the model source (this is what OpsTend does for an adapter with an egress
allowlist). The downloader uses `HTTPS_PROXY`; the server never sees it.

Hosts needed, port 443, only for downloads:

| Host | For |
| --- | --- |
| `huggingface.co` | every model of the table: the file's address, which redirects |
| `*.hf.co` | Hugging Face's storage, where the redirect leads (seen in CI: `us.aws.cdn.hf.co`; the name depends on the region and on Hugging Face) |

A configuration file that names other `url`s needs their hosts instead. After the models
are there, the container needs no outbound connection at all.

CI checks this arrangement on every push ([scripts/ci-container.sh](../scripts/ci-container.sh)):
inside an internal network with such a proxy the image downloads its model and serves;
a direct connection out fails; the proxy refuses another host; the server processes
have no proxy in their environment; and asking the API to download a model gets nothing.

## GPU

The Vulkan image contains Mesa's Vulkan drivers (AMD, Intel) from Debian 13, the same
packages the host installer uses on the machine it was tested on. Pass the render node
(`--device /dev/dri/renderD128`) and make the container's user a member of the group
that owns it (Podman: `--group-add keep-groups`). Without a GPU the Vulkan image runs
on the CPU. The Radeon 8060S test used the render node directly with the numerical
group of that device passed through to the container.
[Hardware measurements](measured.md#qwen4-35b-a3b-on-strix-halo).
