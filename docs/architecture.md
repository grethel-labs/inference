# Architecture

```
client (OpsTend, any OpenAI client)
   │ HTTPS (certificate signed by the installation's own authority), Bearer key
   ▼
llama-server (router) ── --models-preset …/models.ini
   │ loopback, one child per loaded model (--models-max)
   ▼
llama-server (child) ── model file (by SHA-256) [+ draft head] ── CPU or GPU (Vulkan; ROCm and CUDA can be named, not tried)
```

Beside it, optionally, the gateway ([gateway.md](gateway.md)): the only published port
(9445), the OpenAI API for local, subscription and cloud models, and the management
page. It reaches the engine in the application's network on 9444 (the model API) and
9446 (the engine's control API), with the engine's key.

```
client ─ HTTPS 9445 ─▶ gateway ─┬─ 9444, 9446 ─▶ engine (above)
                                ├─ Codex / Antigravity / Ollama (official CLIs, signed in)
                                └─ cloud APIs with a key        ── all out through the allowlist proxy
```

Two ways to run the same thing, from the same code:

| | Host (`bin/service`) | Container (`bin/container`, `inference` in the image) |
| --- | --- | --- |
| Engine | downloaded by `apply`, pinned in the configuration | in the image, pinned in `container/engine.json` |
| Supervised by | systemd | `inference run`, the container's first process |
| Fence | systemd sandbox, nftables | the runtime's network; see [container.md](container.md) |
| State | `/etc/inference` | `/data/state` |
| Models | `/var/lib/inference/models` | `/data/models` |
| Certificate renewal | `inference-renew.timer`, daily | at start and every 12 hours |
| Way back | `upgrade` | at start, or the orchestrator with the previous image |

## In detail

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
  [model table](../models/table.json). The client names the model it wants.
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
  [docs/model-files.md](model-files.md) says what this finds and what it does not.
- **Certificates that renew themselves:** a small certificate authority of the
  installation signs the server certificate. Clients trust the authority, so renewal
  does not touch them.

## Code

- `inference/config.py`: the configuration, strictly parsed. The **allowlist** of
  llama.cpp options is here; nothing else reaches the server.
- `inference/render.py`: turns a configuration into the preset file, the server's
  arguments (the same for host and container), the systemd units and the nftables fence.
- `inference/files.py`: checked, resumable downloads and the engine archive; atomic writes.
- `inference/gguf.py`, `inference/screen.py`: the checks of every model file before the
  engine may read it ([model-files.md](model-files.md)); `inference/templates.py` and
  `templates/`: the reviewed chat templates.
- `inference/malware.py`: the optional ClamAV scan of model files (clamscan, and
  freshclam for its signatures in a container); off by default.
- `inference/control.py`: the engine's control API for the gateway (container only).
- `gateway/`: the gateway; `bin/gateway` its entry point. `gateway/clients.py`: the keys
  of named clients (hashes, constant-time check, switched off at once).
- `inference/certs.py`: the authority and the server certificate (through `openssl`).
- `inference/keys.py`: one key per client; llama.cpp gets a file with keys only.
- `inference/backup.py`: keys and certificates as one archive, checked before restore.
- `inference/manage.py`: the operations of the service contract. `inference/host.py`:
  what only a host has (packages, user, systemd). `inference/container.py`: settings
  from the environment and the supervisor.
- `inference/table.py` and `models/table.json`: the model table (data, checked).
- `inference/api.py`, `inference/bench.py`: the client used by `health` and `bench`.

`bin/service` is the host entry point (the Grethel Labs service contract). Exit codes:
0 done, 1 failed, 2 invalid configuration, 3 not applicable.

## Files on a host

Engine releases in `/opt/inference/engine/<build>-<backend>-<arch>-<sha>`;
`/opt/inference/current` points at the active one, so an engine change is a new folder
and a switch, and going back is switching again. A copy of this tool in
`/opt/inference/tool` for the renewal timer. Models in
`/var/lib/inference/models/<sha256>.gguf`, checked in `models/.quarantine/` (root only;
the unit makes it inaccessible) before they are moved there; the results in
`models/.screening.json`. The reviewed chat templates in `/etc/inference/templates/`. In `/etc/inference`: `api-keys` (`name key`
lines, 0600, root; llama.cpp receives only the keys, through a systemd credential),
`ca.crt`, `ca.key`, `tls.crt`, `tls.key`, `models.ini`, `fence.nft`, and `applied.json`,
the configuration that last ran healthy.

## The fence on a host

An nftables table of its own: only `listen.allow_from` may connect to the port; the
service's user may not open connections out; and the model children's loopback ports,
which have no key, accept connections only from the service's user and root (connections
from anyone else are reset). The systemd unit adds the usual sandbox (no new privileges,
no capabilities, read-only system, private temp).

## Decisions

- **Why llama.cpp:** one binary, GGUF models from anywhere, Vulkan for AMD without ROCm,
  tool calling through each model's own chat template, MTP and other speculative
  decoding, prompt caching, and router mode for several models behind one address.
- **Why the release archive and not llama.cpp's image:** the archive is what the host
  installer uses and what was tested on real hardware, on the same Debian; one checked
  download path for both; and the image then holds nothing but Debian packages, Python
  and that archive.
- **Why an authority of its own:** a server certificate can then be short-lived and
  renew itself while clients keep one long-lived trust anchor. No public CA can issue
  for private addresses, and a self-signed certificate breaks every client at renewal.
- **Why a Python supervisor in the container:** downloads, keys, certificates and the
  way back must happen before and around the server; it is the same code as on the host,
  it forwards signals, and it gives the server a clean environment.
- **Why ClamAV is optional, and clamscan rather than clamd:** it adds known-malware
  signatures, not a check of GGUF; it reads no file over 2 GiB, needs about 1.2 GB of
  memory for its signatures and a host for their updates. Off by default; when on, one
  clamscan per admitted file holds that memory only while it scans
  ([model-files.md](model-files.md#clamav)).
- **Why no proxy of our own in front:** per-key rights would need one. That is a second
  server to secure and keep fast; llama.cpp's key check is used as it is.
