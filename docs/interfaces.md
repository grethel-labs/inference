# Interfaces and compatibility

Every interface other programs and people rely on, the standard it follows, and what
stays stable. [tests/test_contract.py](../tests/test_contract.py) reads the names below
from the code and compares them with [tests/contract.json](../tests/contract.json): a
name that is removed or renamed fails the checks, and so does a new one nobody added
on purpose.

## Overview

| Interface | Where | Standard | Details |
| --- | --- | --- | --- |
| Model API of the engine | port 9444, HTTPS | OpenAI's Chat Completions, Models and Embeddings API; Anthropic's Messages API (both as llama.cpp's server implements them); Prometheus text format for `/metrics` | [Model API of the engine](#model-api-of-the-engine) |
| Model API of the gateway | port 9445, HTTPS, `/v1/` | OpenAI's Chat Completions and Models API, OpenAI's error object | [gateway.md](gateway.md#the-model-api-the-clients-key) |
| Public model API of the gateway | `GATEWAY_PUBLIC_PORT` (OpsTend adapters: 9447), HTTPS, `/v1/models` and `/v1/chat/completions` | As the model API, for person keys (`gwp_`) and local models only; 401 for any other key, 429 with `Retry-After` past the limits | [gateway.md](gateway.md#person-keys-and-the-public-port) |
| Management API of the gateway | port 9445, `/admin/v1/` | OpenAPI 3.1 ([gateway/openapi.json](../gateway/openapi.json), served at `/admin/v1/openapi.json`) | [gateway.md](gateway.md#the-management-api-the-admin-password) |
| Management page of the gateway | port 9445, `/ui/` | HTML with a Content Security Policy (W3C CSP Level 3), cookies per RFC 6265 with `SameSite=Strict` | [gateway.md](gateway.md#the-management-api-the-admin-password) |
| Control API of the engine | `INFERENCE_CONTROL_PORT`, HTTPS | JSON over HTTP (RFC 8259, RFC 9110) | [Control API of the engine](#control-api-of-the-engine) |
| Host commands | `bin/service` | the Grethel Labs service contract ([service.yaml](../service.yaml), `schemaVersion: v0alpha1`) | [operations.md](operations.md), [below](#commands) |
| Container commands | `inference` in the image (`bin/container`) | as the host's | [container.md](container.md#commands) |
| Gateway commands | `gateway` in the gateway image (`bin/gateway`) | one JSON object per command | [below](#commands) |
| Host configuration | a JSON file | JSON (RFC 8259), strictly parsed | [below](#configuration-file-of-a-host) |
| Environment | the images | POSIX environment; `NAME_FILE` for secrets, the convention of Docker's official images | [below](#environment-variables) |
| Model table | [models/table.json](../models/table.json) | JSON, `schema: 1` | [below](#model-table) |
| Model files | downloads | GGUF (ggml's format specification), pinned by SHA-256 (FIPS 180-4) | [model-files.md](model-files.md) |
| OpsTend adapters | [integration/opstend/](../integration/opstend/) | OpsTend's adapter manifest ([adapter.schema.json](../integration/opstend/adapter.schema.json), from OpsTend 1.75.0) and its `ai-model` contract | [integration/opstend/README.md](../integration/opstend/README.md), [below](#opstend-adapters) |
| Images | `ghcr.io/grethel-labs/inference`, `…/inference-gateway` | OCI images; Sigstore signatures; CycloneDX SBOMs; SLSA build provenance through GitHub's attestations | [releasing.md](releasing.md) |
| Versions | `inference/__init__.py`, tags `vX.Y.Z` | Semantic Versioning 2.0.0 | [Compatibility](#compatibility) |

Common to every HTTPS port: TLS 1.2 or newer (RFC 5246, RFC 8446), certificates per
RFC 5280 in PEM (RFC 7468), keys as `Authorization: Bearer KEY` (RFC 6750), JSON bodies
(RFC 8259), streaming as server-sent events (WHATWG HTML, "Server-sent events"), times
in UTC as RFC 3339.

## Model API of the engine

llama.cpp's server, unchanged; every path needs a key except `GET /health`.

| Path | Standard |
| --- | --- |
| `POST /v1/chat/completions` | OpenAI Chat Completions, with `tools`, `tool_choice` and `stream` |
| `GET /v1/models` | OpenAI Models (list) |
| `POST /v1/embeddings` | OpenAI Embeddings, for a model with the option `embedding` |
| `POST /v1/messages` | Anthropic Messages |
| `GET /metrics?model=ID` | Prometheus text exposition format 0.0.4 |
| `GET /health` | `{"status": "ok"}` when the server answers, without a key |

The `model` field names a model of the configuration by its `id`. What llama.cpp offers
beyond these paths belongs to the pinned llama.cpp build and changes with it; `/slots`,
changing `/props` and the web UI are off. Unauthenticated requests get 401.

## Control API of the engine

For the gateway of the same application; off unless `INFERENCE_CONTROL_PORT` is set. It
uses the engine's certificate and only the key of `INFERENCE_API_KEY`; every route
answers 401 without it. Bodies are JSON of at most 64 KiB. Errors are
`{"error": "what to do"}` with the HTTP status.

| Route | |
| --- | --- |
| `GET /control/v1/models` | the model table: per model `downloaded`, `offered`, `fits`, `profiles`, `download` (progress), `checks`; `active`; `refused`; `malware_scan`; `discovery` |
| `POST /control/v1/models` | `{"id": …}` of the table, or `{"repository", "revision", "file", "template"[, "id", "accept_template"]}` of Hugging Face: 202, the download runs; or a full table entry `{"entry": {…}}`: 202, downloaded and kept, nothing restarts |
| `POST /control/v1/active` | `{"id", "profile"}`: llama-server restarts with only that model in that profile; 200 once it answers |
| `DELETE /control/v1/models/{id}` | no longer offered, its files deleted; 409 for the active model |
| `POST /control/v1/discovery/refresh` | read the approved registries now (202; each source at most every 30 seconds; 409 when `INFERENCE_HUB_CATALOG` is empty) |
| `POST /control/v1/admission` | `{"repository", "revision", "files"}`: 202, the engine verifies the approved pinned artifact list in quarantine |
| `GET /control/v1/templates` | the reviewed chat templates |
| `GET /control/v1/authority` | `{"ca_pem": …}`: the authority that signs the engine's certificate; 404 when the certificate is provided without one |

### Full entries and the active model

OpsTend keeps the model table of an installation and hands an engine the entries it
needs. `POST /control/v1/models` with `{"entry": {…}}` takes one entry in the schema of
`models/table.json` (with `draft`, `artifacts`, `embedding_table`, `options` and
`profiles`; `checked` and `needs` are filled in when missing). Every file's revision
must be a full commit, and the engine reads size and SHA-256 of every file from the
Hub's API again before anything else:

| Answer | When |
| --- | --- |
| `202 {"id", "state": "downloading", "pinned"}` | the download into quarantine runs; the files are checked like any model |
| `200 {"id", "state": "updated", "entry_sha256"}` | same id and files, other options, profiles, template or context: the entry is replaced, nothing is downloaded or restarted |
| `400` | not an entry of the schema, or a branch or tag instead of a commit, or options the engine refuses |
| `404` | the Hub does not know the repository, commit or file |
| `409` | a pin differs from the Hub, or the id names another entry here |
| `422 {"error", "profiles"}` | the model fits the memory in no profile |
| `507` | the models volume cannot hold the files that are missing and 5 % more |

Adding does not restart or unload anything. A held entry is checked with its profiles,
not with `INFERENCE_CONTEXT`: a model whose `context_max` is below the engine's context is
taken when one of its profiles fits (a model offered by id or by `INFERENCE_MODELS` still
runs with `INFERENCE_CONTEXT` and must take it). The model is kept on disk
(`state/held.json`) but offered only once it is made active. The same entry again (same id,
same pins) fetches only files that are missing, also for the active model, which keeps
answering; other pins under the same id are refused (`409`).

New options for the same files: when every file of the entry is here, the same id with
a different entry answers `200 "updated"` at once (`downloaded` stays true; the Hub is not
asked). The entry is stored in `state/custom.json` and wins over the image's table from then
on, also after an image update, so OpsTend posts the entry it wants. The running model is not
touched, also when it is the active one: the new entry takes effect at the next
`POST /control/v1/active` (the same profile again is allowed and restarts llama-server).

`entry_sha256` is the SHA-256 of the entry without `checked`, `needs` and `note`, as JSON
with sorted keys, the separators `,` and `:` and UTF-8 not escaped (Python:
`json.dumps(e, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`). Test vector:
`{"id": "x", "options": {"b": 1, "a": "ü"}, "note": "n"}` gives the SHA-256 of
`{"id":"x","options":{"a":"ü","b":1}}`, that is
`75396ce02f0280f1afe8aff01a0713471f57006ae9cb802e444e3e6db8957d66`.
`GET /control/v1/models` gives it per model (the stored entry) and in `active` (the entry the
running model was started with, null after a roll back to the last good configuration),
with `active.entry_changed` true when the two differ: then OpsTend offers to apply the new
options with `/active`.

Profiles: `fast` runs the entry's MTP draft head (`spec-type = draft-mtp`, the
entry's `spec-draft-n-max`) with a context of 262,144 tokens; `long` runs without it,
with the context up to `context_max`. An entry without `profiles` gets `fast` (only with
a `draft`) and `long`. `GET /control/v1/models` gives per model `profiles: {name:
{context, draft, memory_mb, fits[, problem]}}` and at the top `active: {id, profile,
entry_sha256, entry_changed}`
(null until a model was made active). A profile fits when its estimate stays within
`INFERENCE_MEMORY_BUDGET_MIB` and, with `INFERENCE_UNIFIED_MEMORY=1`, when the part that
stays resident (without the embedding table that is mapped and read lazily) leaves the
host 12 GiB of its available memory once the active model is unloaded.

`POST /control/v1/active` with `{"id", "profile"}` renders the presets with only that
model, marked to load at start, and restarts llama-server, not the container. The old
model is unloaded first (the whole process group ends); never are two models loaded.

| Answer | When |
| --- | --- |
| `200 {"id", "profile", "loaded_s"}` | the new model answers |
| `400` | no such profile for this model, or the body is not `{"id", "profile"}` |
| `404` | no such model here |
| `409` | not downloaded and checked yet, another switch runs, or a mounted configuration decides |
| `422 {"error", "stage": "fit"}` | it does not fit; refused before anything is unloaded |
| `502 {"error", "stage", "restored"}` | it did not come up (`stage`: `files`, `start` or `answer`); the previous model is loaded again and `restored` says whether it answers |

The choice is kept in `state/active.json`; when the container starts again, it wins over
`INFERENCE_MODELS`, which is then only the first choice of a new installation. After a
switch only the active model is offered; the previous one stays on disk (also with
`INFERENCE_PRUNE=1`) until `DELETE /control/v1/models/{id}`. A prune keeps every file of
the active entry, whatever its profile uses (the `long` profile leaves the draft head
out, `fast` needs it again), and of the entries held or added; a change of profile
downloads and deletes nothing.

The `discovery` list, also carried through `GET /admin/v1/local/models`, is separate
from the engine's model table. Each candidate has `registry`, `repository`, `reference`,
`state` (`pending`, `fresh`, `stale`, `unavailable`), `installable`, `admission`
(`pending`, `checking`, `verified` or `blocked`, for the revision of the last `discovery_verification`),
`admission_reason`, and `artifacts`. Successful refreshes add `checked_at`, `revision`,
`publisher`, `license`, and `requirements`. Artifact records have `file`,
`size_bytes`, `sha256`, `pin_state` and `malware_scan`. These pins describe the
registry inventory. Engine compatibility and installability remain pending. The
`discovery_verification` object records one engine verification operation. It
lists the requested immutable revision, file paths and per-file results after
the check. `artifacts_verified` is true once every selected file passed.
The Hub form of `POST /control/v1/models` also accepts the configuration's `artifacts`,
`embedding_table`, `tensor_placement`, `quantization` and `options`, plus `context`
and `context_max`. The gateway
forwards these fields to the engine. `GET /control/v1/models` includes the enabled
artifacts and their verification results, the embedding quantization and estimated
memory per model. The same response and `inference status` report
`observed_memory` separately, when the Linux cgroup counter is available.

## Gateway

The model API (`GET /v1/models`, `POST /v1/chat/completions`; `/models` and
`/chat/completions` are the same for clients whose base address lacks `/v1`), `GET
/health`, and the management API under `/admin/v1/` are described in
[gateway.md](gateway.md) and, field by field, in [gateway/openapi.json](../gateway/openapi.json):
`GET /admin/v1/status`, `/admin/v1/health`, `/admin/v1/errors`, `/admin/v1/models`,
`POST /admin/v1/models/refresh?source={name}`,
`POST /admin/v1/models/{id}/settings`, `/admin/v1/models/{id}/check`,
`/admin/v1/models/{id}/load`, `/admin/v1/models/{id}/unload`, `POST /admin/v1/engine/trust`,
`POST /admin/v1/local/admission`, `GET`/`POST /admin/v1/local/models`, `DELETE /admin/v1/local/models/{id}`,
`GET /admin/v1/local/templates`, `GET /admin/v1/subscriptions`,
`POST /admin/v1/subscriptions/{backend}/sign-in`, `/admin/v1/subscriptions/{backend}/code`,
`/admin/v1/subscriptions/{backend}/sign-out`, `GET`/`POST /admin/v1/connections`,
`GET /admin/v1/connections/presets`, `DELETE /admin/v1/connections/{id}`,
`GET`/`POST /admin/v1/clients`, `DELETE /admin/v1/clients/{name}` (keys of named clients),
`GET`/`POST /admin/v1/person-keys`, `DELETE /admin/v1/person-keys/{id}`, `DELETE /admin/v1/person-keys?person=` (keys of people, [gateway.md](gateway.md#person-keys-and-the-public-port)),
`GET`/`POST /admin/v1/emergency`, `POST /admin/v1/emergency/providers`,
`POST /admin/v1/emergency/grants`, `DELETE /admin/v1/emergency/grants/{name}`,
`DELETE /admin/v1/emergency/grants/{name}/{alias}`, `POST /admin/v1/emergency/approve`
([the emergency path](gateway.md#the-emergency-path)),
`POST`/`DELETE /admin/v1/session`, `GET /admin/v1/openapi.json`.

Each route takes exactly one kind of credential: `/v1/` a client's key (the shared
`GATEWAY_API_KEY`, or the key of a named client, [gateway.md](gateway.md#client-keys)), `/admin/v1/` the admin password (`GATEWAY_ADMIN_PASSWORD`) or the
page's session, the public port a person key alone; `GET /health`, `GET /admin/v1/openapi.json` and the session itself need
none. The checks try every route of the OpenAPI document without a credential and with
each wrong one.

**Errors** are OpenAI's error object, `{"error": {"message", "type", "param", "code"}}`,
with the HTTP status. The message says what to do; the `code` is stable:

| Code | Status | Meaning |
| --- | --- | --- |
| `invalid_api_key`, `invalid_admin_password` | 401 | the credential is missing, wrong or (a client key) switched off; the words are the same for all |
| `csrf` | 403 | a change through the page's session without the header `X-Gateway-UI: 1` |
| `model_not_allowed` | 403 | the key's scope (at most `GATEWAY_KEY_SCOPE`) does not reach the model's class |
| `rate_limited`, `tokens_exhausted` | 429 | a person key past its requests a minute or its tokens a day (public port; `Retry-After` says when); `tokens_exhausted` also a client key that has used its budget (no `Retry-After`) |
| `key_expired` | 401 | a client key past its expiry |
| `invalid_alias`, `invalid_expires`, `invalid_tokens` | 400 | a limit of a new client key that is not a model id, not a time to come, not a whole number of tokens |
| `key_exists` | 409 | a person has a key of that name |
| `invalid_person`, `too_many_keys` | 400 | a person that is not 1 to 64 letters, digits, `.`, `_`, `@` or `-`; 20 keys of one person, 5,000 in all |
| `client_exists` | 409 | a client key of that name exists; switch it off first |
| `invalid_name`, `too_many_clients` | 400 | a client name that is not 1 to 63 small letters, digits or `-`; 500 client keys exist |
| `model_required`, `messages_required`, `invalid_model`, `invalid_scope`, `invalid_json`, `invalid_request` | 400 | the request is incomplete or malformed |
| `tools_unsupported` | 400 | the Codex and Antigravity CLIs answer in text only |
| `context_length_exceeded` | 400 | the conversation is longer than the backend takes |
| `model_not_found`, `model_hidden` | 404 | the model is gone, or hidden by the administrator |
| `not_found`, `unknown_backend`, `no_engine` | 404 | no such route, subscription backend, or engine |
| `unknown_catalog` | 404 | refresh needs a subscription backend or cloud connection name |
| `catalog_not_ready` | 409 | connect the account or provider before refreshing |
| `catalog_unavailable` | 502 | the provider model listing could not be read |
| `not_local` | 400 | load and unload are for local models |
| `request_too_large` | 413 | a body over 8 MiB |
| `method_not_allowed` | 405 | `/admin/v1/session` takes POST and DELETE |
| `busy`, `quota_exhausted` | 429 | the backend's queue is full; the plan's or provider's limit is reached |
| `not_signed_in`, `alias_unresolved`, `connection_broken` | 503 | sign in first; no model stands for the alias; the connection's key cannot be decrypted |
| `timeout` | 504 | no answer within `GATEWAY_TIMEOUT` |
| `backend_failed`, `upstream_error`, `upstream_down`, `engine_down`, `engine_error`, `engine_control`, `engine_untrusted`, `sign_in_failed` | 502 (or the upstream's 4xx) | a backend, provider or the engine failed; the message names it |
| `invalid_settings`, `invalid_id`, `invalid_kind`, `invalid_url`, `invalid_key`, `invalid_ca`, `invalid_models`, `invalid_code`, `no_code_needed` | 400 | a management request with a wrong field |
| `no_sign_in` | 409 | a code was sent while no Google sign-in waits for one |
| `internal_error`, `gateway_error` | 500, other | the gateway failed; its log says why |
| `emergency_not_shareable`, `emergency_waiting`, `emergency_off` | 503 | emergency path: the request is not marked `X-Data-Class: shareable`; a person has to approve this outage; it was switched off |
| `emergency_content_refused`, `emergency_secret_found` | 422 | tools, files or an unknown field; something that looks like a password, key or token |
| `emergency_too_large` | 413 | larger than the grant lets out |
| `emergency_budget` | 429 | the key's requests, tokens or time are used up |
| `emergency_failed` | 502 | no provider of the chain answered |
| `invalid_alias`, `invalid_chain`, `invalid_limits`, `provider_not_approved` | 400 | a grant with a wrong field, or a provider nobody approved |
| `unknown_client`, `unknown_provider`, `unknown_grant`, `unknown_engine` | 404 | no such client key, provider, grant or engine |
| `no_incident` | 409 | nothing to approve: the engine answers |

**Fields** of `GET /v1/models`: OpenAI's `id`, `object`, `created`, `owned_by`, then
`class`, `backend`, `tools`, `available`, `context_tokens`, `loaded`, `size_bytes`,
`memory_mb`, `default`, `scores` (`performance`, `price`, `price_performance`),
`in_aliases`, `visible`; an alias has `alias` and `resolves_to`. `GET /admin/v1/models`
adds `scored_by`. Remote entries include `catalog_state` (`fresh`, `stale`, or
`unavailable`), `catalog_access` (`account` or `unconfirmed`), and
`catalog_checked_at` (the last successful refresh time, or null). Other fields
without a value are left out.

The `client-key-limits` feature there signals client keys with `alias`, `expires` and
`tokens` ([gateway.md](gateway.md#limits-of-a-client-key)).

The `catalog-refresh` feature in `GET /admin/v1/status` signals support for the manual
refresh route. It returns `source` and `catalog` (`state`, `access`, `checked_at` and
optional `error`), also shown per source in status, subscriptions and connections.
Check `catalog.state` even on HTTP 200: a failed upstream refresh can keep a stale
snapshot. A public listing or manually configured fallback carries unconfirmed
access. Account listings still depend on the provider's runtime quotas and limits.

## Commands

All print one JSON object with `--format json` (the gateway's always; the one exception is
`gateway client-key-add`, which prints the key on one line). Exit codes: 0
done, 1 failed (also unhealthy, or an upgrade that went back), 2 invalid configuration,
3 not applicable here.

- **`bin/service OPERATION --config PATH`** (host): `validate`, `plan`, `apply`,
  `upgrade`, `status`, `health`, `bench`, `models`, `key`, `connect`, `certificate`,
  `backup`, `restore`, `destroy`. Options: `--model`, `--load`, `--unload`, `--add`,
  `--revoke`, `--list`, `--client`, `--purge`, `--prune`, `--renew`, `--renew-if-due`,
  `--new-authority`, `--to`, `--from`.
- **`inference OPERATION`** (engine image): `run` (the default), `validate`, `fetch`,
  `status`, `health`, `bench`, `models`, `key`, `connect`, `certificate`, `backup`,
  `restore`, `prune`, with the same options; and `client-key-add NAME` (prints the key
  alone on its first line; the server restarts to take it) and `client-key-revoke NAME`
  (a name without a key is no error).
- **`gateway OPERATION`** (gateway image): `run` (the default), `connection`,
  `client-key-add [--scope S] NAME` (prints the key alone on its first line, not a JSON
  object; `S` is `local`, `subscription` or `cloud`, never farther than `GATEWAY_KEY_SCOPE`; the
  options may come before the name, and `--` ends them), `client-key-revoke NAME`, `client-keys`,
  `sign-in BACKEND`, `sign-in-code gemini CODE`, `sign-in-status`, `sign-out BACKEND`,
  `status`, `health`. `BACKEND` is `codex`, `gemini` or `ollama`.
  The emergency path: `emergency-status`, `emergency-provider NAME`,
  `emergency-provider-remove NAME`, `emergency-grant --alias A --to MODEL [--to MODEL]
  [--redact] [--ask-first] [--beyond-scope] [--limit NAME=NUMBER] NAME`, `emergency-revoke NAME`,
  `emergency-approve --alias A NAME`, `emergency-on`, `emergency-off`.

`build-engine`, `build-scanner` and `build-tools` run while an image is built; they are
not part of the interface.

`connect` and the gateway's `connection` print the object a client needs:
`{"api": "openai", "url", "ca_pem", "models": [{"id", "context_tokens", "tools",
"default"}]}`, from `connect` also `client` and `api_key`, from the gateway also each
model's `class`. While the gateway has no model ready, `connection` still succeeds with
`url` and `ca_pem`, an empty `models` list and a `note` that says what to do.

## Configuration file of a host

JSON, every key checked; an unknown key is refused with its name.

- top level: `service` (`"inference"`), `environment`, `engine`, `listen`, `models`;
  optional `models_max`, `defaults`, `malware_scan` (`"off"` or `"on"`),
  `memory_budget_mib` (positive integer, admission threshold and the host unit's
  `MemoryMax`) and `unified_memory` (boolean);
- `engine`: `name` (`"llama.cpp"`), `build`, `backend`, `arch`, `sha256`;
- `listen`: `host`, `port`, `names`, `allow_from`;
- each model: `id`, `model`, `license`; optional `draft`, `projector`, `options`,
  `default`, `tools`, `template` (required in practice: a model without one is refused
  with the reason), `accept_template`, `artifacts`, `quantization`, `embedding_table` and
  `tensor_placement`;
- each legacy file (`model`, `draft`, `projector`) takes `url`, `sha256`, `size`.
  The primary `model` may instead identify a pinned Hub file with `repository`, `revision`,
  `file`, `sha256` and `size`.
- each artifact needs `type` (`shard`, `ple`, `draft` or `projector`), its pinned Hub file
  and a boolean `required`. Optional `quantization` records the file's quantization.
  Optional files require `enabled: true` to participate. Enabled files always pass the
  same admission checks as required files.
- `embedding_table` accepts `placement` (`auto` or `cpu`), `lazy_mode` (`auto`, `on`, `off`)
  and `load_mode` (`auto`, `none`, `mmap`, `mlock`, `mmap+mlock`, `dio`). Explicit lazy
  loading needs CPU placement and mmap.
- `tensor_placement` maps exact GGUF tensor names to `CPU` or a numbered buffer of the
  selected backend (for example `Vulkan0`). The service generates the paths and the
  llama.cpp arguments from these fields and the verified files.

`defaults` and each model's `options` take only these llama.cpp options (the
allowlist of [inference/config.py](../inference/config.py)): `ctx-size`, `n-gpu-layers`,
`flash-attn`, `batch-size`, `ubatch-size`, `threads`, `threads-batch`, `parallel`,
`kv-unified`, `cache-type-k`, `cache-type-v`, `cache-reuse`, `cache-ram`,
`ctx-checkpoints`, `spec-type`, `spec-draft-n-max`, `spec-draft-n-min`,
`n-gpu-layers-draft`, `mmap`, `mlock`, `reasoning`, `reasoning-effort`,
`reasoning-budget`, `n-predict`, `fit`, `sleep-idle-seconds`, `embedding`, `pooling`.
The names are stable; what llama.cpp does with a value belongs to its build.

## Environment variables

**Engine image** ([container.md](container.md#configuration)): `INFERENCE_MODELS`,
`INFERENCE_CONTEXT`, `INFERENCE_MODELS_MAX`, `INFERENCE_THREADS`, `INFERENCE_CONFIG`,
`INFERENCE_NAMES`, `INFERENCE_CLIENT`, `INFERENCE_API_KEY` or `INFERENCE_API_KEY_FILE`,
`INFERENCE_TLS_CERT` / `INFERENCE_TLS_CERT_FILE` and `INFERENCE_TLS_KEY` /
`INFERENCE_TLS_KEY_FILE`, `INFERENCE_PORT`, `INFERENCE_HOST`, `INFERENCE_GO_BACK`,
`INFERENCE_PRUNE`, `INFERENCE_START_SECONDS`, `INFERENCE_VULKAN_DEVICES`,
`INFERENCE_MALWARE_SCAN`, `INFERENCE_CONTROL_PORT`, `INFERENCE_CONTROL_CLIENTS` (`1`:
clients' keys may use the control API too; default `0`), `INFERENCE_TRIAL` (`1`: a
trial of a copy, see below; default `0`).

**Trial of a copy** (`INFERENCE_TRIAL=1`): what an orchestrator runs on a sealed copy of
an engine before it updates the original. The start checks the configuration and the
model table as usual (`INFERENCE_MODELS` must name models of the table), the
certificate and keys, then starts llama-server with no model: `GET /health` answers and
`GET /v1/models` gives an empty list. `state/active.json` and `INFERENCE_MODELS` are not
loaded, and nothing is downloaded (no model, no ClamAV signatures, no registry). The
control API reads (`GET /control/v1/models` with `"trial": true`); every writing route
answers `409` with an error that says `trial`. Nothing in the state volume changes
except `status.json` (`"result": "trial"`): no `applied.json`, no prune, no `active.json`
or `held.json`. Keys and certificate are made only if the copy has none, as at any start.

Table-driven configuration also accepts `INFERENCE_PARALLEL`, `INFERENCE_CACHE_TYPE`,
`INFERENCE_EMBEDDING_PLACEMENT`, `INFERENCE_EMBEDDING_LAZY`, `INFERENCE_EMBEDDING_LOAD_MODE`,
`INFERENCE_MEMORY_BUDGET_MIB` and `INFERENCE_UNIFIED_MEMORY`. The [container settings](container.md#configuration)
describe their values.

**Gateway image** ([gateway.md](gateway.md#settings-environment)): `GATEWAY_API_KEY`,
`GATEWAY_ADMIN_PASSWORD`, `GATEWAY_SECRET_KEY` (each also as `GATEWAY_API_KEY_FILE`,
`GATEWAY_ADMIN_PASSWORD_FILE`, `GATEWAY_SECRET_KEY_FILE`), `GATEWAY_NAMES`,
`GATEWAY_ENGINE_URL`, `GATEWAY_ENGINE_KEY` or `GATEWAY_ENGINE_KEY_FILE`,
`GATEWAY_ENGINE_CONTROL_PORT`, `GATEWAY_DEFAULT_SCOPE`, `GATEWAY_KEY_SCOPE`,
`GATEWAY_BACKENDS`, `GATEWAY_TIMEOUT`, `GATEWAY_QUEUE`, `GATEWAY_PORT` (9445),
`GATEWAY_HOST` (`0.0.0.0`), `GATEWAY_DATA` (`/data`), `GATEWAY_PUBLIC_PORT` (off), `GATEWAY_PERSON_RATE` (30),
`GATEWAY_PERSON_TOKENS_DAY` (2000000). Further engines, as OpsTend names
them, for n = 1 to 99: `OPSTEND_AI_ENGINE_n_URL`, `_TOKEN`, `_CA_FILE`, `_NAME`,
`_CONTROL_PORT`.

**Not part of the interface**, for the tests and the image builds:
`INFERENCE_DATA`, `INFERENCE_ENGINE`, `INFERENCE_RUN`, `INFERENCE_TABLE`, `INFERENCE_HUB`,
`GATEWAY_OPT`, `GATEWAY_CODEX`, `GATEWAY_OLLAMA`, `GATEWAY_AGY`, `GATEWAY_OLLAMA_PORT`,
`GATEWAY_OLLAMA_CATALOG`, `GATEWAY_GOOGLE_SETTINGS`, `GATEWAY_CONTROL_HOST`. They may
change in any release.

`INFERENCE_HUB_CATALOG` selects approved local discovery sources.
`INFERENCE_HUB_RULESET` names the locally approved scanner manifest (see
[container.md](container.md)).

Both images also take `HTTPS_PROXY` (and `NO_PROXY`) for their downloads; llama.cpp
never sees it.

## Model table

[models/table.json](../models/table.json): `{"schema": 1, "models": [...]}`; each entry
has `id`, `name`, `purpose`, `repository`, `revision`, `file`, `size`, `sha256`,
`license`, `context`, `context_max`, `needs` (`memory_mb`, `gpu`), `tools`, `checked`,
`template`, and optionally `options`, `draft`, `note`, `accept_template`, `artifacts`,
`embedding_table`, `tensor_placement`, `quantization` and `memory_profile`. The curated
`qwen4-35b-a3b` memory profile describes the Qwen4 35B-A3B architecture.

## OpsTend adapters

Seven manifests in [integration/opstend/](../integration/opstend/), the engines'
`provides: [ai-engine]`, the others `[ai-model]`. Stable: the adapter ids, the setting names with their variables and types,
the action ids, the services' ports and volume paths.

| Manifest (id) | Settings | Actions |
| --- | --- | --- |
| `adapter.yaml`, `adapter-vulkan.yaml` (`inference`, `inference-vulkan`) | `model`, `names`, `context`, `malware_scan`, `api_key` | `connection` |
| `inference-gateway.yaml`, `inference-gateway-vulkan.yaml` (`inference-gateway`, `inference-gateway-vulkan`) | `names`, `local_model`, `context`, `hub_catalog`, `malware_scan`, `default_scope`, `key_scope`, `subscriptions`, `person_rate`, `person_tokens_day`, `api_key`, `admin_password`, `secret_key`, `engine_key` | `connection`, `sign-in-status`, `sign-in-codex`, `sign-in-gemini`, `sign-in-ollama`, `sign-out-codex`, `sign-out-gemini`, `sign-out-ollama`, `client-key-add`, `client-key-revoke`, `emergency-status`, `emergency-on`, `emergency-off` |
| `inference-gateway-remote.yaml` (`inference-gateway-remote`) | `names`, `default_scope`, `key_scope`, `subscriptions`, `person_rate`, `person_tokens_day`, `api_key`, `admin_password`, `secret_key` | as above |
| `inference-engine.yaml`, `inference-engine-vulkan.yaml` (`inference-engine`, `inference-engine-vulkan`) | `model`, `names`, `context`, `hub_catalog`, `malware_scan`, `gateway_models`, `api_key` | `connection`, `client-key-add`, `client-key-revoke` |

The Vulkan manifests also expose `parallel`, `cache_type`, `embedding_placement`,
`embedding_lazy`, `embedding_load_mode`, `memory_budget_mib` and `unified_memory`.
Choose the embedding quantization and model weights by selecting a pinned model variant.

The model ids a setting offers as options (`qwen3.5-4b`, `qwen3-0.6b`) stay in the model
table while the setting offers them.

## Compatibility

Versions follow Semantic Versioning 2.0.0. In versions 0.x any release may change the
interface, and the changelog says how. For versions 1.0.0 and later:

**Stable** within a major version: everything this page names, that is

- the paths, methods, credentials, request fields, response fields and error `code`s of
  the gateway's model and management APIs ([gateway/openapi.json](../gateway/openapi.json))
  and of the engine's control API;
- the model API paths of the engine listed above;
- the commands, their options, their JSON output fields and the exit codes;
- the configuration file's keys and the names of the allowlisted llama.cpp options;
- the environment variables of both images, except those named as not part of it;
- the model table's format;
- the OpsTend adapters' ids, settings (name, variable, type, offered options), actions,
  ports and volume paths;
- the images' names, user (10001), ports (9444, 9446, 9445), volume paths (`/data`,
  `/data/models`, `/data/state`) and that the state of one version is read by the next.

A **minor** version may add: routes, fields, error codes, commands, options, variables,
settings, adapter actions, models of the table. A client ignores fields it does not know.
A **patch** version fixes without adding to the interface.

**Not part of it, and changed in any release:** the llama.cpp build in the image and
what it does beyond the paths above; the model table's entries other than the
adapters' options, the scores and the rules behind aliases (`local:high` may stand for
another model after an update; OpsTend uses explicit ids for that reason); the versions
of Codex, Ollama, Antigravity and ClamAV; the wording of messages (the `code` is
stable); the log's lines; the management page's layout; the variables named as not
part of the interface.

**Security comes first.** A check that refuses what was accepted before (a model file,
a template, a request) may arrive in any release when it closes a hole; the changelog
says what changed and what to do.

**Deprecation.** Something stable is deprecated before it is removed: the notes of
that release list it under **Deprecated**, with what replaces it (written in
`docs/releases/X.Y.Z.md`, see [releasing.md](releasing.md)), and
where possible the program says so too (a warning in the log or a `deprecated` field).
It keeps working for the rest of that major version and is removed only in the next
major version, whose changelog lists it under **Removed**.

**How it is checked.** [tests/test_contract.py](../tests/test_contract.py) reads the
names above from the code (the OpenAPI document, the error codes, the response fields,
the commands, the configuration keys, the variables, the model table's format, the
adapter manifests) and compares them with [tests/contract.json](../tests/contract.json).
A missing or changed name fails; a new one fails until it is documented here and
written into the contract (`python3 tests/test_contract.py --write`).
