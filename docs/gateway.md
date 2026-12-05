# The gateway

One OpenAI-compatible API and a management page for three classes of models, on one
port (9445, HTTPS):

| Class | Models | Through |
| --- | --- | --- |
| `local` | the engine of this repository (llama.cpp, CPU or Vulkan) | the engine's API in the application's own network; never published |
| `subscription` | ChatGPT through OpenAI's **Codex** CLI, **Gemini** through Google's **Antigravity** CLI, **Ollama** cloud models of a signed-in account | the unmodified official tools, each signed in with its owner's account |
| `cloud` | Anthropic, any OpenAI-compatible API (OpenAI, Gemini's OpenAI endpoint, Mistral, OpenRouter, one's own), Ollama Cloud with a key | HTTPS with an API key the administrator adds |

The image is `ghcr.io/grethel-labs/inference-gateway`; the engine is the image
`ghcr.io/grethel-labs/inference` beside it. A gateway without an engine works the same
without the `local` class (the adapter `inference-gateway-remote.yaml`).

**What was tried:** unit tests against stand-ins for every backend; in CI the gateway
with the engine on amd64 and arm64 under Docker and under rootless Podman with
OpsTend's options, behind an allowlist proxy, with a local model answering and calling a
tool. On lab nodes run by OpsTend: the gateway without local models installed and
updated by OpsTend, answering through Codex with a real ChatGPT account. **Not tried:
Gemini, signed-in Ollama or a cloud provider with a real account**, and the gateway with
the engine installed by OpsTend.

## Model ids

`SOURCE:MODEL`. The source is everything before the first `:`.

| Id | Means |
| --- | --- |
| `local:qwen3.5-4b` | a model of the engine (the model table's id) |
| `codex:default`, `codex:gpt-…` | the plan's default model, or a model the Codex CLI lists |
| `gemini:default`, `gemini:…` | the same for Google's CLI |
| `ollama:gpt-oss:120b` | an Ollama cloud model |
| `anthropic:claude-…` | a cloud connection's id, then the provider's own model id (it may hold `:` and `/`) |

Ids are stable: they come from the model table, the tools' lists and the providers'
lists, never from position. A model that is gone (unknown, removed, no longer listed by
its provider) answers **404 `model_not_found`**; a hidden one 404 `model_hidden`.

## Aliases and scores

Aliases are `SCOPE:TIER` (`local:high`, `subscription:medium`, `cloud:low`) and
`SOURCE:TIER` (`codex:high`, `gemini:low`, `ollama:medium`, `anthropic:high`):

- `high`: the best performance score;
- `medium`: the best price-performance score (the geometric mean of the two);
- `low`: the best price score among models with a performance of at least 30.

Ties go to the better performance, then the id. A `local` alias takes only models the
engine has loaded: it never makes the engine load one. `:default` models are not chosen
for aliases unless the administrator says so. The answer names the model an alias
resolved to: the header `X-Model-Resolved` and the answer's `model` field. An alias with
no model behind it answers 503 `alias_unresolved`.

Scores are 0–100 for `performance` and `price` (100 = cheapest). They come from
[gateway/scores.json](../gateway/scores.json) (a maintained table of rules), else from a
heuristic on the name; the administrator can override both per model. Per model the
administrator also sets `in_aliases` (false: never chosen for an alias, still callable)
and `visible` (false: not listed, not chosen, refused by id).

**OpsTend uses explicit ids** (it picks models itself with the data below). **Other
clients** may use aliases or explicit ids.

## The model API (the client's key)

`Authorization: Bearer API_KEY` (the setting `api_key`).

- `GET /v1/models?scope=local|subscription|cloud`: the models and aliases of the scope.
  Scopes are cumulative: `subscription` lists local and subscription models, `cloud`
  lists all. Without `scope`, the setting `default_scope` (default `local`). Per model:
  `class`, `backend`, `context_tokens`, `tools`, `loaded`, `available`, `size_bytes` and
  `memory_mb` (local), `scores` (`performance`, `price`, `price_performance`),
  `in_aliases`, `visible`; per alias `alias` and `resolves_to`.
- `POST /v1/chat/completions`: OpenAI's chat format, streaming included.
  - **Tools** are passed on to local and cloud models (translated for Anthropic and
    Ollama Cloud) and to Ollama. The Codex and Antigravity CLIs answer in text only: a
    request with tools gets 400 `tools_unsupported`.
  - A limit reached at a provider (rate limit, quota) answers 429 `quota_exhausted` and
    shows on the management API until a request succeeds again.
- `GET /health`: `{"status": "ok"}`, without a key and without anything else.
- `GET /models` and `POST /chat/completions` are the same as under `/v1/`, for clients
  whose base address lacks `/v1`.
- Errors are OpenAI's error object with a stable `code`; the codes and their statuses
  are listed in [interfaces.md](interfaces.md#gateway).

The setting `key_scope` (default `cloud`) is the farthest class the key reaches: a list
asked for farther is cut there, and a chat with a farther model answers 403.

## The management API (the admin password)

`Authorization: Bearer ADMIN_PASSWORD` (the setting `admin_password`), or the page's
session. The client's key opens nothing here, and the admin password nothing under
`/v1/`. Everything is in [gateway/openapi.json](../gateway/openapi.json), served at
`/admin/v1/openapi.json`:

| | |
| --- | --- |
| `GET /admin/v1/status`, `/health`, `/errors` | version, scopes, engine, backends and connections with their errors and limits; the last errors (no keys, no prompts) |
| `GET /admin/v1/models?scope=` | all models, hidden ones too, with where their scores came from |
| `POST /admin/v1/models/{id}/settings` | `performance`, `price`, `in_aliases`, `visible` |
| `POST /admin/v1/models/{id}/check` | a four-token answer: `ok`, `seconds`, the error |
| `POST /admin/v1/models/{id}/load`, `/unload` | load or unload a local model |
| `GET /admin/v1/local/models` | the engine's model table: downloaded, offered, `fits` (memory of the engine's container, GPU), load state, download progress, the checks of each file (with ClamAV's result when the scan is on), refused files, `malware_scan` (on or off, the signatures' age) |
| `POST /admin/v1/local/models` | `{"id": …}` of the table, or a GGUF file of Hugging Face `{"repository", "revision", "file", "template"}`: pinned, checked, downloaded, offered ([model-files.md](model-files.md)) |
| `DELETE /admin/v1/local/models/{id}` | offer it no longer and delete its files |
| `GET /admin/v1/local/templates` | the reviewed chat templates |
| `GET /admin/v1/subscriptions`, `POST …/{backend}/sign-in`, `/code`, `/sign-out` | signed in, account, errors, limit reached; signing in and out |
| `GET`, `POST /admin/v1/connections`, `GET …/presets`, `DELETE …/{id}` | cloud connections; keys go in and never come out |

The page at `/ui/` signs in with the same password (a cookie `Secure; HttpOnly;
SameSite=Strict`, 12 hours; changes need the header `X-Gateway-UI`, which a form of
another site cannot send; a wrong password costs a second). It loads nothing from
elsewhere: `default-src 'none'`, scripts and styles from itself only.

## Secrets

Three generated secrets, all different: `api_key` (clients), `admin_password` (people
and OpsTend's management calls), `secret_key` (encrypts the cloud keys: AES-256-GCM, the
key derived with HKDF-SHA256, the connection id as associated data). A fourth,
`engine_key`, is shared by gateway and engine. The engine's certificate is trusted on
first use and pinned; after the engine's state is reset, `POST /admin/v1/engine/trust`
accepts its new one.

Sign-ins of the CLIs live in the gateway's state volume, one folder per backend
(`/data/state/codex`, `gemini`, `ollama`, mode 0700; the gateway runs with umask 077, so
what the tools write there is readable by the gateway's user only), never in logs or
action output. Codex is told to keep its sign-in in a file there
(`cli_auth_credentials_store="file"`), not in a keyring. Ollama's server, which the
gateway starts for the `ollama` backend, listens on loopback only and needs no key there:
like the engine's model children, loopback belongs to the container, so run nothing
else in it. The tools get only `PATH`, locale, time zone, the proxy and CA settings
of the gateway's environment, no secret of the gateway.

## Subscriptions

- **Codex:** `codex login --device-auth` (an address and a one-time code), then
  `codex exec` with a read-only sandbox, no user configuration and no rules, in an empty
  folder per request. Whether Codex's own sandbox (bubblewrap) starts in a container is
  shown in CI's log only.
- **Gemini:** Google's Antigravity CLI (`agy -p`), downloaded at first use from its
  pinned release and checked against its SHA-256. Signing in shows an address; the code
  Google shows afterwards goes into the page (or `POST …/gemini/code`). **Using a
  personal Google account through a CLI from a server may be against Google's terms; it
  is at the account owner's own risk.**
- **Ollama:** Ollama's own server on loopback, signed in to ollama.com, cloud models
  only: nothing is pulled into the container.

Each backend has its own queue (`GATEWAY_QUEUE`, default 4 waiting) and a time limit per
answer (`GATEWAY_TIMEOUT`, default 240 s). Subscriptions are used with their owner's
account under the provider's terms, for this application's clients; the gateway is not
a proxy for others. Claude is offered through a cloud connection with an Anthropic API
key, not through a subscription.

## Network

The gateway reaches out only through the application's allowlist proxy. The adapter
names the hosts: `huggingface.co`, `*.hf.co` (the engine's model downloads),
`database.clamav.net` (ClamAV's signatures for the engine, used only when its setting
`malware_scan` is on);
`auth.openai.com`, `chatgpt.com` (Codex); `ollama.com`; `accounts.google.com`,
`oauth2.googleapis.com`, `www.googleapis.com`, `cloudcode-pa.googleapis.com`,
`daily-cloudcode-pa.googleapis.com` (Gemini), `github.com`,
`release-assets.githubusercontent.com` (the Antigravity download); `api.openai.com`,
`api.anthropic.com`, `generativelanguage.googleapis.com`, `api.mistral.ai`,
`openrouter.ai` (the presets for cloud connections). A connection to another address
needs its host added to the allowlist.

## Settings (environment)

| Variable | |
| --- | --- |
| `GATEWAY_API_KEY`, `GATEWAY_ADMIN_PASSWORD`, `GATEWAY_SECRET_KEY` | required, 32–256 characters, all different; or `…_FILE` |
| `GATEWAY_NAMES` | names and addresses in the certificate (default `localhost`) |
| `GATEWAY_ENGINE_URL`, `GATEWAY_ENGINE_KEY` | the engine, e.g. `https://engine:9444`; without, no local class |
| `GATEWAY_ENGINE_CONTROL_PORT` | the engine's control API (default 9446) |
| `GATEWAY_DEFAULT_SCOPE`, `GATEWAY_KEY_SCOPE` | `local`, `subscription` or `cloud` (defaults `local`, `cloud`) |
| `GATEWAY_BACKENDS` | `codex,gemini,ollama` by default; empty for none |
| `GATEWAY_TIMEOUT`, `GATEWAY_QUEUE` | seconds per answer (default 240, 5 to 3600); requests waiting per backend (default 4) |
| `GATEWAY_PORT`, `GATEWAY_HOST` | where it listens (9445, `0.0.0.0`) |
| `GATEWAY_DATA` | the data folder (`/data`): `state` (sign-ins, cloud keys sealed, the certificate) and `tools` (Google's CLI) |
| `HTTPS_PROXY`, `NO_PROXY` | the allowlist proxy for every connection out; passed on to the CLIs |

Every interface with its standard, and what stays stable: [interfaces.md](interfaces.md).
