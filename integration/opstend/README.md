# OpsTend integration

OpsTend talks to this service as an OpenAI-compatible model server. There are two ways
to bring them together.

**What was tried:**

- A host installation connected by hand, with OpsTend 0.27 and Zorec using tools, on
  one machine.
- The adapter manifests: checked on every push against a copy of OpsTend's adapter
  schema ([adapter.schema.json](adapter.schema.json), from OpsTend 0.36.0), and the
  image is started in CI under rootless Podman with the options OpsTend gives a
  container ([scripts/ci-podman.sh](../../scripts/ci-podman.sh)).
- **Not tried: an installation by a running OpsTend**, and a GPU in a container.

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
  and a generated secret `api_key`.
- **Volumes:** `models` at `/data/models` (no backup: the files come back by download)
  and `state` at `/data/state` (backup: keys, certificate authority, certificate).
- **Network:** port 9444 on the LAN; outbound only through OpsTend's allowlist proxy to
  `huggingface.co` and `*.hf.co`, port 443, for model downloads. The model server itself
  is started without the proxy settings and cannot use it.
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
  model. The table has `needs.memory_mb` per model.
- **A changed model is a restart** with the new setting. The manifests set
  `INFERENCE_GO_BACK=0`: a start that does not become healthy exits with code 1, so
  that OpsTend's own way back applies.
- **An upgrade is a new image tag** on the same volumes; going back is the previous tag.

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
