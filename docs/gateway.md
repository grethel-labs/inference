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

## The model API (a client's key)

`Authorization: Bearer API_KEY`: the shared key (the setting `api_key`), or the key of a
named client ([below](#client-keys)).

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

The setting `key_scope` (default `cloud`) is the farthest class a client's key reaches: a
list asked for farther is cut there, and a chat with a farther model answers 403. A
client key may be limited further ([below](#client-keys)), never farther.

## Client keys

The shared key (`api_key`) is OpsTend's own. Every other client can have a key of its own:
named, made by the gateway, shown once, switched off without a restart. OpsTend does this
for an application whose adapter says `uses: [{slot: ai-model}]`: it runs the actions
`client-key-add` and `client-key-revoke` of this gateway's adapter and seals the key
itself; nobody types it.

| What | How |
| --- | --- |
| Make a key | `gateway client-key-add [--scope local\|subscription\|cloud] [--alias ALIAS] [--expires TIME\|--for MINUTES] [--tokens N] [--] NAME`, in the container (`podman exec`) or as the adapter's action **Make a key for a client**. It prints the key, alone, on the first line, and never again. `POST /admin/v1/clients` `{"name", "scope"?, "alias"?, "expires"?, "tokens"?}` answers the same with `key`. The three optional ones are [limits](#limits-of-a-client-key). |
| List | `gateway client-keys` or `GET /admin/v1/clients`: `name`, `scope`, `created`, `alias`, `expires`, `tokens`, `tokens_used` (each `null` when not set) and `expired`; never a key or a hash |
| Switch off | `gateway client-key-revoke NAME` (the action **Switch off a client's key**) or `DELETE /admin/v1/clients/NAME`. The key is refused from the next request on; no other key is touched. A name without a key is no error: it answers `"revoked": false`. |

- **Names** are 1 to 63 small letters, digits or `-`, not starting with `-`; one key per
  name. Making a second key for a name answers 409 `client_exists`: switch the first off
  before (the old key cannot be shown again). At most 500 clients.
- **The key** is `gwk_` and 43 characters of 256 random bits. The gateway keeps only a
  salted, slow hash of it (PBKDF2-HMAC-SHA256, 20,000 rounds, the salt derived from
  `secret_key`, which is not in the state volume), with the name, scope and time, in `state/clients.json` (mode 0600, in the
  volume that is backed up, so a restore keeps the keys). The file alone, a backup or a
  copied volume, cannot be used to test a guess. A changed `secret_key` makes every client
  key stop matching, as it does for the stored keys of cloud connections: the start says
  so, `GET /admin/v1/clients` shows an `error`, and the keys are made again. A file that
  cannot be read stops the start instead of being taken for "no keys".
- **Checking** hashes the presented key and compares it with the hash of every client and
  of the shared key, all of them, always, with `hmac.compare_digest`: the time does not
  show which key was near or how many there are. Every wrong key, one that never existed,
  one that was switched off or one that is only close, gets the same 401 `invalid_api_key`,
  with the same words.
- **Rights.** A client key opens `GET /v1/models` and `POST /v1/chat/completions` and nothing
  else: not the management API, not the page, not another client's data, not the
  providers, connections or sign-ins. It can use the models its scope reaches, which are
  also the subscriptions signed in (ChatGPT through Codex, and so on) when the scope is
  `subscription` or `cloud`: the owner's plans are used for this application's clients,
  as before with the shared key, and a client only ever gets an answer, never a sign-in,
  a token or a provider key. `--scope local` keeps one client to this machine's models.
  The scope is one of exactly `local`, `subscription`, `cloud` (anything else exits 2 and
  makes no key); one above `GATEWAY_KEY_SCOPE` is refused (exit 1, no key). Without
  `--scope` a key gets `GATEWAY_KEY_SCOPE`: choosing a narrower default for an
  application is the caller's job (OpsTend passes `--scope`). That setting stays the limit
  for every key, also for keys made earlier.
- **Logs.** The log line of a request says the client's name (`client=NAME`), never a key;
  no error text, answer, status, list or the page's error list holds a key or a hash.
- **Not built:** a limit of requests per minute per client (there are the queue and time
  limit per backend, shared by all clients) and a place for keys on the management page;
  use the commands or the API.

### Limits of a client key

A key can carry any of three limits, given when it is made; they are not changed
afterwards. A key without them behaves as before. `GET /admin/v1/status` names
`client-key-limits` in `features`: a gateway without it ignores these fields in the API
and would make a key **without** limits, so a caller that needs them checks first.

| Limit | How | Past it |
| --- | --- | --- |
| **Expiry** | `expires`: a time to come, RFC 3339 with its zone (`2030-01-31T12:00:00Z`); the command also takes `--for MINUTES` | From that moment 401 `key_expired` on the whole model API. A request that runs at that moment ends. The key stays in the list (`expired: true`) for 7 days, then it is removed and answers like any unknown key |
| **Budget** | `tokens`: a whole number, the tokens of all its answers together | 429 `tokens_exhausted`, without `Retry-After`: the budget does not come back |
| **One model** | `alias`: one model id or alias as `GET /v1/models` lists it (`local:low`, `local:qwen3.5-4b`) | A request that names anything else is 403 `model_not_allowed`, also the model the alias stands for. `GET /v1/models` shows this key only that entry, whatever `scope` it asks for, or nothing while it cannot be used |

- **The budget** is checked before a request and counted after it, from `usage` of the
  answer (for a stream, its last part; the gateway asks for it with
  `stream_options.include_usage`). The request that passes the budget runs to its end, the
  next one is refused; requests sent **at the same time** can each pass the check, so a
  budget is not a hard ceiling. An answer that says no usage, or a stream that breaks off
  before saying it, is **estimated**: one token for four characters of the messages, tools
  and answer. Error answers count nothing. The count is written to the file at once.
- **The key's scope** still holds: an `alias` beyond it is refused at each request. The
  alias is not checked for existence when the key is made.
- A field that is given must be good (`null` is not "no limit"): 400 `invalid_expires`,
  `invalid_tokens` or `invalid_alias`, and no key is made.
- **Going back** to a version without limits: keys with limits are kept apart in
  `clients.json`, which that version does not read, so they do not work there (and are
  dropped at its next change) instead of working without limits.

**What was tried:** the checks in `tests/test_client_keys.py` and `tests/test_client_key_limits.py` against the real server on
loopback with stand-ins for every backend (making, using, switching off at once, two
clients, wrong and revoked keys, every management route with a client key, constant-time
comparison, the file, the log and the commands). **Not tried** with a running OpsTend or
on a lab node.

## The emergency path

While the local engine is down, **chosen** requests of **chosen** applications can be
answered by a provider you approve. It is off until you allow it, per client key and per
local model or alias. What you allow:

```
gateway emergency-provider codex
gateway emergency-grant --alias local:high --to codex:default --to anthropic:MODEL -- billing
```

A request goes to a provider only when all of this holds:

| | |
| --- | --- |
| The engine is down | the gateway's own check of the engine's health failed 3 times in a row (every 5 s). An error of a request, an overload, a slow or stalled answer or another certificate never counts. |
| A grant covers it | the client's own key (never the shared one) and exactly the model it asks for |
| It is marked | the header `X-Data-Class: shareable`. Missing, unknown or `confidential` stays. **Your application decides what it marks**; the gateway cannot tell. |
| It is text only | `messages` with text, and the numbers `temperature`, `top_p`, penalties, `seed`, `stop`. Tools, functions, files, images, audio, tool results and every other field keep the whole request here. What is sent is built anew from the accepted fields. |
| It is small enough | 32 KiB by default |
| No secret is seen | private keys, bearer and basic credentials, common cloud and forge keys, web tokens, `password=` and the like, addresses with a password: refused, or replaced by `[removed]` with `--redact`. A scan finds shapes; it is **not** a guarantee. |
| Budget is left | per client: 30 requests and 50,000 tokens an hour, 200 requests and 200,000 tokens an outage, 2 hours an outage, answers of at most 1,024 tokens (`--limit`) |
| The provider is approved | `emergency-provider NAME`; a grant names concrete models, in the order they are tried. The client cannot name a provider or a model. |
| The way is the proxy | the connection goes through the outbound proxy (`HTTPS_PROXY`), whose allowlist must hold the provider's host. Without a proxy nothing is sent. |

An answer says so: `X-Fallback: emergency`, `X-Fallback-Reason: local_engine_down`,
`X-Model-Requested` and `X-Model-Resolved`. The log line names client, model, destination,
class and size, never content; the same holds for the status and the error list, where a
provider's own words about such a request are left out.

`GET /admin/v1/emergency` (also in `/admin/v1/status`) shows `active`, `since`, `count`,
`by_client`, `to`, `waiting` and the `last` outage; at `/admin/v1/emergency` also
`available`: the providers a chain may name, with their hosts and models. `emergency-off` ends every grant at
once. A grant with `--ask-first` answers 503 until a person approves the outage
(`emergency-approve`). Switching a client's key off removes its grants.

The engine counts as back after 6 good checks in a row, at least 2 minutes after the
outage began, and a real short answer. Requests in flight finish.

A grant keeps to the scope of the client's key: a key made with `--scope local` gets no
grant to a provider unless the grant is made explicitly beyond it (`--beyond-scope`,
`"beyond_scope": true`). Never farther than `GATEWAY_KEY_SCOPE`. Subscriptions and cloud
accounts are used under their provider's terms, and the data is where the provider
keeps it: that is your decision.

**What was tried:** `tests/test_emergency.py`, against the real server on loopback with
stand-ins for the engine, a provider and the proxy: every case above. **Not tried:**
a real engine failing, a real provider or account, the proxy of a running OpsTend, a
subscription's command-line tool. With one engine, "down" means that engine.

## The management API (the admin password)

`Authorization: Bearer ADMIN_PASSWORD` (the setting `admin_password`), or the page's
session. A client's key opens nothing here, and the admin password nothing under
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
| `GET`, `POST /admin/v1/clients`, `DELETE …/{name}` | keys of named clients ([Client keys](#client-keys)); the key is in the answer to `POST` only |

The page at `/ui/` signs in with the same password (a cookie `Secure; HttpOnly;
SameSite=Strict`, 12 hours; changes need the header `X-Gateway-UI`, which a form of
another site cannot send; a wrong password costs a second). It loads nothing from
elsewhere: `default-src 'none'`, scripts and styles from itself only.

## Secrets

Three generated secrets, all different: `api_key` (the shared client key; named clients' keys are made at run time and kept as hashes), `admin_password` (people
and OpsTend's management calls), `secret_key` (encrypts the cloud keys: AES-256-GCM, the
key derived with HKDF-SHA256, the connection id as associated data; it also keys the
hashes of client keys). A fourth,
`engine_key`, is shared by gateway and engine. The engine's certificate is trusted on
first use and pinned (`engine.pem`). Over a connection that showed the pinned
certificate, the gateway asks the engine's control API for the authority that signed it
and keeps that too (`engine-ca.pem`); a renewed certificate is taken only when that
authority signed it, and any other is refused. After the engine's state is reset,
`POST /admin/v1/engine/trust` accepts its new certificate and authority.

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

## Several engines

The gateway can use engines that run as services of their own, besides or instead of the
one in its application. Each local model is listed once; it is answered by an engine that
has it, one with it loaded first, and by the next when that one does not answer. The
answer's `x-engine` header names the engine. With a `_CA_FILE`, the engine's certificate
and address are verified against that authority; a certificate that does not verify is an
error and is not treated as an outage. The emergency path starts only when **no** engine
answers: while one of several is lost, the models only it had give errors.

Separately wired engines use the gateway's HTTP proxy (`HTTPS_PROXY`) when configured,
unless the engine is listed in `NO_PROXY`. The proxy opens a CONNECT tunnel to each
engine's API and control ports. TLS still authenticates the engine through the tunnel.
A refused tunnel fails the connection. The bundled engine is reached directly.

The management API takes `?engine=NAME` for the model table (`/admin/v1/local/...`) and
for trusting a certificate anew; without it, the first. An engine reached with a client's
key lets the gateway change its models only if the engine says so
(`INFERENCE_CONTROL_CLIENTS=1`).

## Person keys and the public port

For people instead of applications: the owner of the fleet lets named people use the
local models from outside (apps, coding tools, Home Assistant) through the public entry,
each with a key of their own. Who may have one is decided outside the gateway (OpsTend
checks the Directory and makes or switches off the keys through the management API); the
gateway knows only person, key name and key.

- **A second port**, `GATEWAY_PUBLIC_PORT` (off when unset; the OpsTend adapters set 9447),
  with the same certificate as 9445. It takes **person keys and nothing else**: not the
  shared key, not an application's key, not the admin password. A person key does not open
  port 9445 either. Everything but the model API is "no such endpoint" there: no
  management API, no page.
- **The model API of the local models only**: `GET /v1/models` (also `/models`) lists the
  local models and their aliases; `POST /v1/chat/completions` (also `/chat/completions`)
  answers from a local model. A model of a subscription or a cloud connection, by id or
  through an alias, is refused with 403 `model_not_allowed` whatever is signed in: sharing
  a subscription with other people would break the providers' terms. The emergency path
  never serves a person key. The gateway has no `/v1/completions` or `/v1/embeddings`, so
  the public port offers models and chat only.
- **One answer for every wrong key.** A key that never existed, was switched off, is only
  close, or is of another kind gets the same 401 `invalid_api_key`.
- **Limits per key**: `GATEWAY_PERSON_RATE` requests a minute (default 30) and
  `GATEWAY_PERSON_TOKENS_DAY` tokens per UTC day (default 2,000,000, counted from what the
  answers say they used; a request is refused once the day's tokens are used up, so the
  last one may exceed it). Past either: 429 (`rate_limited`, `tokens_exhausted`) with
  `Retry-After`. Refused requests do not use up the rate. A streamed request is sent with
  `stream_options.include_usage` so that its tokens are counted.
- **One audit line per request** in the log: `audit person=… key='…' model=… tokens=…
  status=… METHOD /path`. Never the prompt, the answer or a key. A request with a wrong key
  has a line without a person.

Management (admin password, port 9445 only; the contract with OpsTend):

| What | How |
| --- | --- |
| Make | `POST /admin/v1/person-keys` `{"person", "name"}` → 201 `{"id", "person", "name", "key", "created"}`; the key (`gwp_` and 256 random bits) is in this answer only |
| List | `GET /admin/v1/person-keys[?person=USER]` → `{"keys": [{"id", "person", "name", "created", "last_used", "requests_today", "tokens_today"}]}`; never a key or a hash |
| Switch off one | `DELETE /admin/v1/person-keys/ID` → 204; an id that is not there is no error |
| Switch off a person's | `DELETE /admin/v1/person-keys?person=USER` → `{"revoked": n}` |

`person` is 1 to 64 letters, digits, `.`, `_`, `@` or `-` (a Directory user name); `name` a
label of 1 to 63 letters, digits, spaces, `.`, `_` or `-`, one per person (409
`key_exists`); at most 20 keys per person and 5,000 in all (400 `too_many_keys`). Keys are
kept as the keys of clients are: a salted slow hash (PBKDF2-HMAC-SHA256, the salt derived
from `secret_key`), compared with all of them in constant time, in `state/persons.json`
(mode 0600, in the volume that is backed up) with the use counters (written every 30
seconds and when the gateway stops). A switched-off key is refused by the next request,
with no restart; a changed `secret_key` makes every person key stop matching. Making and
switching off leave an `audit` line too.

## Settings (environment)

| Variable | |
| --- | --- |
| `GATEWAY_API_KEY`, `GATEWAY_ADMIN_PASSWORD`, `GATEWAY_SECRET_KEY` | required, 32–256 characters, all different; or `…_FILE` |
| `GATEWAY_NAMES` | names and addresses in the certificate (default `localhost`) |
| `GATEWAY_ENGINE_URL`, `GATEWAY_ENGINE_KEY` | the engine, e.g. `https://engine:9444`; without, no local class |
| `GATEWAY_ENGINE_CONTROL_PORT` | the engine's control API (default 9446) |
| `OPSTEND_AI_ENGINE_n_URL`, `_TOKEN`, `_CA_FILE`, `_NAME`, `_CONTROL_PORT` | further engines ([below](#several-engines)); OpsTend sets them |
| `GATEWAY_DEFAULT_SCOPE`, `GATEWAY_KEY_SCOPE` | `local`, `subscription` or `cloud` (defaults `local`, `cloud`) |
| `GATEWAY_BACKENDS` | `codex,gemini,ollama` by default; empty for none |
| `GATEWAY_TIMEOUT`, `GATEWAY_QUEUE` | seconds per answer (default 240, 5 to 3600); requests waiting per backend (default 4) |
| `GATEWAY_PORT`, `GATEWAY_HOST` | where it listens (9445, `0.0.0.0`) |
| `GATEWAY_PUBLIC_PORT` | the public port for person keys, local models only ([above](#person-keys-and-the-public-port)); off unless set (the OpsTend adapters: 9447) |
| `GATEWAY_PERSON_RATE`, `GATEWAY_PERSON_TOKENS_DAY` | per person key: requests a minute (default 30), tokens a day (default 2,000,000) |
| `GATEWAY_DATA` | the data folder (`/data`): `state` (sign-ins, cloud keys sealed, the certificate) and `tools` (Google's CLI) |
| `HTTPS_PROXY`, `NO_PROXY` | the allowlist proxy for every connection out; passed on to the CLIs |

Every interface with its standard, and what stays stable: [interfaces.md](interfaces.md).

### Refresh remote model listings

The gateway refreshes connected cloud and subscription listings periodically and
rechecks after sign-in or connection replacement. An administrator can also
select **Refresh models** on the management page. If a listing fails, its last
successful result stays visible and marked stale until the next successful
refresh. Stale models remain available by explicit ID subject to provider
access. Aliases skip stale listings. Ollama Cloud's public catalogue and cloud
APIs without a verified account-specific listing use **Unconfirmed access**.
OpenRouter is refreshed through its account-filtered model listing. Selecting a model still depends
on the provider's account permissions and quotas. A refresh only requests
metadata, and hosted models are not downloaded or scanned locally.
