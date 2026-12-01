# OpsTend integration

**Status: tested in the lab** (OpsTend 0.27 with Zorec using tools).

OpsTend talks to this service as an OpenAI-compatible model server. `connect` gives what
OpsTend needs, in one JSON object:

```sh
sudo bin/service connect --config /etc/inference.json --client opstend --format json
```

```json
{"api": "openai", "url": "https://192.0.2.10:9444/v1", "ca_pem": "-----BEGIN CERTIFICATE-----…",
 "api_key": "…", "models": [{"id": "qwen3.6-35b-a3b", "context_tokens": 262144, "tools": true, "default": true}]}
```

In OpsTend: **Settings → Zorec & AI → add a model source → "Model server in my network"**:
address = `url`, API key = `api_key`, certificate = `ca_pem`, model = a model's `id`,
context = its `context_tokens`. Zorec then calls OpsTend's tools through the model
(OpsTend 0.27 and later).

Measured through OpsTend with Qwen3.6-35B-A3B: answers after looking things up in
2.4–5.5 s; a change offered as a button that a person approves.

Found while connecting: with thinking on, the model spent OpsTend's short test reply
on thoughts and returned no text, and every answer took twice as long. The example
configuration therefore sets `reasoning: off` and offers a second entry with thinking.

The lab's model container runs this service since 1 December 2026, reached through a
TCP relay on its host: `listen.host` is the container's own address, `listen.allow_from`
the relay, and `listen.names` the address clients use. Found while moving it there: bound
to one address, `apply` checked itself on 127.0.0.1 and waited for ever; and the GPU
devices passed into the container belonged to a group not called `render`. Both fixed.
