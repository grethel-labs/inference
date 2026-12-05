<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/logo-dark.svg">
    <img src="assets/brand/logo-light.svg" alt="inference by Grethel Labs" width="300">
  </picture>
</p>

# inference

A local model API for the fleet: language models on your own hardware, behind one
**OpenAI-compatible** API, fast, with models that are easy to switch. OpsTend's assistant
Zorec uses it; any program that speaks the OpenAI chat API can.

**Status: 1.0.** What stays stable within 1.x, and how a change is announced:
[docs/interfaces.md](docs/interfaces.md#compatibility). Two ways to run it:

- **On a host** (`bin/service`, Debian with systemd): tested on one AMD Strix Halo machine
  (Radeon 8060S, Vulkan), in a Debian 13 container. That is where the measurements below
  come from. The operations added since (upgrade, certificate authority, backup) were
  tried only in CI, on a CPU.
- **As a container image** (`ghcr.io/grethel-labs/inference`): built and tried in CI on
  amd64 and arm64, on a CPU with small models; installed, updated and reconfigured by
  OpsTend on lab nodes, on a CPU. **Not tried: a GPU in a container.**

Not tried at all: ROCm, CUDA, NVIDIA or Intel GPUs.

Beside it, the **gateway** (`ghcr.io/grethel-labs/inference-gateway`): one API and a
management page for local models, the owner's subscriptions (ChatGPT through Codex,
Gemini through Google's Antigravity CLI, Ollama) and cloud APIs with a key.
[docs/gateway.md](docs/gateway.md). Tried in CI with the engine; not tried with a real
subscription or cloud account.

## What it is

- **Engine:** [llama.cpp](https://github.com/ggml-org/llama.cpp)'s server in *router
  mode*: one address, several models, each loaded when it is asked for. We write no engine.
- **API:** `POST /v1/chat/completions` (with tool calling and streaming), `GET /v1/models`,
  `POST /v1/embeddings`, and llama.cpp's Anthropic-compatible `/v1/messages`. The `model`
  field picks the model. llama.cpp's own `GET /metrics?model=ID` (Prometheus format) is
  on, behind the key.
- **Speed:** flash attention; on a GPU a quantised KV cache (8-bit), so long windows fit; prompt
  caching, so the next turn of a conversation reads only what is new; MTP speculative
  decoding where the model ships a draft head; the whole model in GPU memory.
- **Switching models:** each model is a few lines in the configuration, or an id from the
  [model table](models/table.json). The client names the model it wants.
- **Sealed in:** TLS, one API key per client, and no way out for the server: on a host a
  systemd sandbox and an nftables fence, in a container the runtime's network. Only
  tuning options reach llama.cpp (an allowlist); its built-in agent tools, file access
  and web UI are never turned on.
- **Checked downloads:** engine and models from a fixed release or revision, with their
  size and SHA-256. Anything else is deleted, not used.
- **Checked model files:** only GGUF; the header is read by range requests before the
  download, the whole file is checked in quarantine before the engine may read it, and
  the engine uses reviewed chat templates, never the one inside a file. Optionally (off
  by default) ClamAV scans each file it can read whole for known malware.
  [docs/model-files.md](docs/model-files.md) says what this finds and what it does not.
- **Certificates that renew themselves:** a small certificate authority of the
  installation signs the server certificate. Clients trust the authority, so renewal
  does not touch them.

## Measured

`bin/service bench`, on the machine above, 30 November 2026 (llama.cpp b12835, Vulkan,
host installation):

| Model | Reads a prompt | Writes | Next turn (9k tokens cached) | Tool call and answer |
| --- | --- | --- | --- | --- |
| Qwen3.6-35B-A3B, UD-Q4_K_XL, MTP | 1,368 tokens/s | 91 tokens/s (MTP: 92 % accepted) | 0.9 s | 0.7 s, correct |
| Gemma 4 26B-A4B, UD-Q4_K_M, MTP | 327 tokens/s | 11 tokens/s | 5.7 s | 3.0 s, correct |

Gemma was fully in GPU memory and is still slow on this engine and GPU; without its
draft head it wrote 8.6 tokens/s. Qwen is the default for that reason.

The CPU image in CI, on GitHub-hosted runners with 4 CPU threads, 3 December 2026
(llama.cpp b12359), `inference bench`, two runs:

| Model | Reads a prompt | Writes | Next turn (9k tokens cached) | Tool call and answer |
| --- | --- | --- | --- | --- |
| Qwen3.5 4B, Q4_K_M | 36 and 53 tokens/s | 6.8 and 8.5 tokens/s | 24 and 17 s | 5.3 and 4.3 s, correct |

The one run with the quantised KV cache read 25 and wrote 4.5 tokens/s, so this model's
entry in the model table leaves that option out. Runners differ; these are not exact.

## Run it as a container

```sh
podman volume create inference
podman run -d --name inference --read-only --tmpfs /tmp --cap-drop=ALL \
  -v inference:/data -p 9444:9444 \
  -e INFERENCE_MODELS=qwen3.5-4b -e INFERENCE_NAMES=192.0.2.10 \
  ghcr.io/grethel-labs/inference:VERSION
podman exec inference inference connect --client me     # address, authority, a key, models
```

The first start downloads the model (2.7 GB for `qwen3.5-4b`), checks it, makes the keys
and the certificate, and starts llama.cpp. `VERSION` is a release of this repository;
`VERSION-vulkan` is the image with the Vulkan backend. Everything else, including the
network rules the container needs from its runtime: [docs/container.md](docs/container.md).

## Run it on a host

Requires a Debian-like Linux with `python3` and systemd, root, and for `vulkan` a GPU
visible as `/dev/dri/renderD*` (in a container, pass `/dev/dri/renderD128` and `/dev/kfd`).

```sh
cp examples/config.json /etc/inference.json   # set listen.names and listen.allow_from
sudo bin/service plan    --config /etc/inference.json     # what would be downloaded
sudo bin/service apply   --config /etc/inference.json     # install or update
sudo bin/service health  --config /etc/inference.json     # API up, the default model calls a tool
sudo bin/service bench   --config /etc/inference.json     # speed and tool calling per model
sudo bin/service connect --config /etc/inference.json --client opstend   # what a client needs
```

`apply` can be run again at any time; it downloads only what is missing and restarts only
when something changed. Keys: `key --add NAME`, `key --revoke NAME`, `key --list`.

### Adding a model

Add an entry to `models` with the file's `url` at a fixed revision (`/resolve/<commit>/`),
its `size` and `sha256` (Hugging Face shows both), its reviewed chat `template` (one of
[templates/](templates/index.json); `chatml` is a generic one), and options from the
allowlist, then run `upgrade`. The file is checked before it is used
([docs/model-files.md](docs/model-files.md)). Two entries may share one file with different options; the example has
Qwen with and without thinking.

`reasoning: off` keeps a model from thinking before it answers: agents that call tools are
then several times faster, and short answers are not spent on thoughts.

## Operating it

[docs/operations.md](docs/operations.md): upgrading the engine or the models with a way
back, certificate renewal, backup and restore, keys, metrics.

## Connecting OpsTend

See [integration/opstend](integration/opstend/README.md): by hand to a running service,
or as an application OpsTend installs from the adapter manifests there.

## Interfaces

[docs/interfaces.md](docs/interfaces.md): every API, command, setting and environment
variable with the standard it follows, and what stays stable between versions.

## Limits

- llama.cpp keys have no roles: every key may use every model, load and unload them and
  read the metrics. Give keys only to programs you trust with the models. What no key
  can do here: change server settings, see other clients' prompts (`/slots` is off), or
  make the server download anything.
- In router mode each model runs as a child process that listens on loopback without a
  key. On a host the fence lets only the service itself and root connect to them. In a
  container, loopback belongs to the container; run nothing else in it.
- A restart interrupts requests. Adding or revoking a key, renewing the certificate and
  `upgrade` restart the server.
- The model table's memory figures are estimates from the models' metadata, except where
  the table says they were measured.
- No Windows, no macOS, no engines other than llama.cpp.

Apache-2.0. Models keep their own licences, named per model in the configuration and in
the model table.
