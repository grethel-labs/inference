<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/logo-dark.svg">
    <img src="assets/brand/logo-light.svg" alt="inference by Grethel Labs" width="339">
  </picture>
</p>

<p align="center"><b>Local language models behind one OpenAI-compatible API, on your own hardware.</b></p>

inference runs [llama.cpp](https://github.com/ggml-org/llama.cpp)'s server on a machine of
yours and puts its models behind one **OpenAI-compatible** API: TLS, one key per client,
checked downloads, and models that are easy to switch. Beside it, the **gateway** puts
local models, the owner's subscriptions and cloud APIs behind one port. OpsTend installs
both as applications, and its assistant Zorec uses them.

**Status: 1.1.0.** What stays stable within 1.x: [docs/interfaces.md](docs/interfaces.md#compatibility).
What was tried:

- **On a host** (`bin/service`, Debian with systemd): one AMD Strix Halo machine (Radeon
  8060S, Vulkan), in a Debian 13 container. The operations added since (upgrade,
  certificate authority, backup) were tried only in CI, on a CPU.
- **As a container image** (`ghcr.io/grethel-labs/inference`): in CI on amd64 and arm64,
  on a CPU with small models; installed, updated and reconfigured by OpsTend on nodes of
  a fleet, on a CPU.
- **The gateway** (`ghcr.io/grethel-labs/inference-gateway`): in CI with the engine;
  installed and updated by OpsTend without local models, answering through Codex with a
  real ChatGPT account.
- **Not tried:** a GPU in a container; the gateway with the engine installed by OpsTend;
  ROCm, CUDA, NVIDIA or Intel GPUs; Gemini, signed-in Ollama or cloud providers with real
  accounts.

[Architecture](docs/architecture.md) · [Container](docs/container.md) · [Gateway](docs/gateway.md) · [Model files](docs/model-files.md) · [Operations](docs/operations.md) · [Interfaces](docs/interfaces.md) · [OpsTend integration](integration/opstend/README.md) · [Security](SECURITY.md) · [Changelog](CHANGELOG.md)

## What it is

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/engine-dark.svg">
  <img src="docs/diagrams/engine-light.svg" alt="A client calls inference over HTTPS with its key; inference passes only allowlisted options to llama.cpp in router mode, which runs one child per loaded model on the CPU or GPU; model files are downloaded from Hugging Face at a fixed revision and checked in quarantine first">
</picture>

- **Engine:** llama.cpp's server in *router mode*: one address, several models, each
  loaded when it is asked for. We write no engine.
- **API:** `POST /v1/chat/completions` (tool calling, streaming), `GET /v1/models`,
  `POST /v1/embeddings` and llama.cpp's Anthropic-compatible `/v1/messages`. The `model`
  field picks the model.
- **Sealed in:** TLS, one key per client, an allowlist of llama.cpp options, and no way
  out for the server (on a host a systemd sandbox and an nftables fence, in a container
  the runtime's network).
- **Checked downloads and model files:** fixed releases and revisions with size and
  SHA-256; only GGUF, checked whole in quarantine; reviewed chat templates; optionally
  ClamAV ([docs/model-files.md](docs/model-files.md)).
- **Fast:** on the Strix Halo machine, Qwen3.6-35B-A3B read 1,368 and wrote 91 tokens/s
  and answered the next turn of a conversation in 0.9 s ([docs/measured.md](docs/measured.md)).

Each point in detail: [docs/architecture.md](docs/architecture.md#in-detail).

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

What happens at every start:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/start-dark.svg">
  <img src="docs/diagrams/start-light.svg" alt="The configuration is checked, missing model files are downloaded into quarantine and checked, keys and certificates are made or renewed, llama.cpp starts, and if the default model answers the configuration is remembered, otherwise the last healthy one is used again">
</picture>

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

Adding a model: [docs/operations.md](docs/operations.md#adding-a-model).

## The gateway

One OpenAI-compatible API on port 9445 and a management page for local models,
subscriptions signed in through the official tools, and cloud APIs with a key. Model ids
name their source (`local:qwen3.5-4b`, `codex:default`).
[docs/gateway.md](docs/gateway.md).

For people outside the fleet there is a second port (`GATEWAY_PUBLIC_PORT`, off unless set): it
takes only **person keys** and serves the local models alone, with a rate and a daily token
limit per key and an audit line per request ([docs/gateway.md](docs/gateway.md#person-keys-and-the-public-port)).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/gateway-dark.svg">
  <img src="docs/diagrams/gateway-light.svg" alt="A client calls the gateway on port 9445 with one key; the gateway reaches the engine in the application network, the signed-in Codex, Antigravity and Ollama tools, and cloud APIs through the allowlist proxy">
</picture>

## In an OpsTend fleet

OpsTend runs inference or the gateway as an application that fills its **AI model** slot
(`provides: [ai-model]`). The catalog of OpsTend 1.0 carries the adapters of release 1.0.0 (release 1.1.0 adds the actions that make a key for each
application that uses the gateway); OpsTend
installs the container, updates it after a try on a copy of its data, changes its
settings, and reads address, certificate authority and models with the action **Show the
connection data**. Zorec then calls the model with the key OpsTend generated.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/opstend-dark.svg">
  <img src="docs/diagrams/opstend-light.svg" alt="OpsTend installs, updates and configures the inference or gateway container on a node of the fleet and reads its connection data; the container fills the ai-model slot; Zorec calls it over HTTPS with the generated api_key">
</picture>

OpsTend can also hand the engine a model of its own table and switch to it while the
container keeps running: `POST /control/v1/models` with the full entry downloads and
checks it beside the running model, and `POST /control/v1/active` with `{"id",
"profile"}` restarts llama-server with that model, the old one unloaded first. Profiles:
`fast` (MTP draft head, 262,144 tokens) and `long` (no draft head, up to the model's
maximum). [Interfaces](docs/interfaces.md#full-entries-and-the-active-model).

Tried with OpsTend: the engine on a CPU with a small model, and the gateway without local
models. Connecting a running service by hand, the manifests and what OpsTend has to
handle: [integration/opstend](integration/opstend/README.md).

## Operating it

[docs/operations.md](docs/operations.md): upgrading the engine or the models with a way
back, certificate renewal, backup and restore, keys, metrics.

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
  the table says they were measured. [The Qwen4 Vulkan profile](docs/container.md#qwen4-on-128-gib-unified-memory)
  includes an external embedding table, concurrent context settings and a memory budget.
- No Windows, no macOS, no engines other than llama.cpp.

## Security

- Model files are untrusted input: only GGUF is accepted, every file is pinned (commit,
  size, SHA-256) and its header is read before anything is downloaded.
- A client's key (the shared one, or one made for each named client and switched off at
  once) opens only the model API, the gateway's admin password only its
  management API and page; keys of cloud connections are encrypted at rest.
- Every connection out of the gateway goes through the application's allowlist proxy.
- Released images are signed. What each check finds and what it does not:
  [SECURITY.md](SECURITY.md) and [docs/model-files.md](docs/model-files.md).

## Tests

| Check | What it proves |
| --- | --- |
| `ruff`, `mypy --strict`, `shellcheck` | lints and types |
| `python3 -m unittest discover -s tests` | the engine, the gateway, the malware scan, the service contract and the OpsTend adapter, without network; the diagrams match their sources |
| `scripts/ci-host.sh` on amd64 and arm64 | install on a host, upgrade, go back, renew, back up and restore, with systemd and nftables |
| The image on amd64 and arm64, and under rootless Podman with OpsTend's options | it runs sealed, serves a client, and survives a restore and an upgrade from the released image |
| `scripts/ci-gateway.sh` | the gateway and the engine together, behind the allowlist proxy |
| CodeQL | code scanning |

All of them run in CI on every pull request; a release runs the image checks again on
the pushed images before they are signed.

## Diagrams

PlantUML in [`docs/diagrams/`](docs/diagrams/), drawn with
[excaliplant](https://github.com/grethel-labs/excaliplant) in the Grethel Labs light and
dark themes. After changing a source, run `scripts/render-diagrams.sh` (Node.js 20+) and
commit the result; `tests/test_diagrams.py` checks that the drawings match their sources.

## Related

[advisories](https://github.com/grethel-labs/advisories) · [OpsTend](https://github.com/grethel-labs/opstend). OpsTend installs this service through the adapter in [integration/opstend](integration/opstend).

## License

Apache-2.0. Models keep their own licences, named per model in the configuration and in
the model table. Logo: [docs/branding.md](docs/branding.md).
