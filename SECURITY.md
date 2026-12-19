# Security policy

Security fixes are made for the latest 1.x release, as a new patch release; versions
0.x get none. Report vulnerabilities privately through
[GitHub Security Advisories](https://github.com/grethel-labs/inference/security/advisories/new),
with a redacted reproduction. Never post API keys in an issue.

Released images are signed; [docs/releasing.md](docs/releasing.md) says how to check one.

## Model files

A model file is untrusted input: llama.cpp parses it in C++, and it carries a chat
template that shapes every prompt. This service therefore:

- uses **only GGUF**; pickle formats (`.bin`, `.pt`, `.pth`, `.ckpt`, …) are refused by
  name, with the reason;
- **pins** every file (commit, size, SHA-256), also files added on the gateway's page,
  whose pins come from Hugging Face's API before anything is downloaded;
- **reads the header by range requests before downloading**, with a bounded parser of its
  own, and refuses a file whose data does not end exactly at its pinned size, whose
  tensors leave the file or overlap, or whose shipped chat template shows commands,
  addresses or trigger words;
- **downloads into quarantine**, never more than the pinned size, checks the whole file there (size, SHA-256, layout, zero
  padding), and only then lets the engine see it; any failure deletes the file and
  records the reason, shown in the management API and page;
- **never uses the template inside a file**: the engine gets a reviewed template from
  [templates/](templates/index.json), chosen per model;
- keeps the engine without network and without tools, with llama.cpp pinned to one
  checked build.

What this does **not** find: weights trained to misbehave (a backdoor in the numbers),
a flaw in llama.cpp's own reader (fixed by updating llama.cpp), data hidden inside
tensors. ClamAV can scan each file for known malware as well (off by default); gguf-radar
is not used. Every check with what it finds, and the reasons, are in
[docs/model-files.md](docs/model-files.md).

## Gateway

A client's key opens only the model API (the shared key, or the key of a named client:
kept as a hash, compared in constant time, switched off at once and never shown again),
the admin password only the management API and page (the checks try every route with
each wrong credential, and with a client key); keys of cloud
connections are encrypted at rest and never shown again; the public port
(`GATEWAY_PUBLIC_PORT`, off unless set) takes person keys alone (same hashing; one answer for every
wrong key), serves local models only, never a subscription or cloud model, has no management API and
no page, limits requests and tokens per key and writes an audit line without the prompt
([docs/gateway.md](docs/gateway.md#person-keys-and-the-public-port)); sign-ins of the subscription
tools stay in the gateway's state volume, readable by the gateway's user only; every
connection out goes through the application's allowlist proxy. Nothing of a request for a
local model goes elsewhere unless a person allowed it for that client and model
([the emergency path](docs/gateway.md#the-emergency-path): off by default, only requests
the client marks shareable, text only, budgets, one switch; the secret scan is best
effort). The management page
builds its elements without HTML from data and runs under `default-src 'none'`.
[docs/gateway.md](docs/gateway.md) has the details, including what was not tried.
