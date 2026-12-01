# inference

A local model API for the fleet: language models on your own hardware, behind one
**OpenAI-compatible** API, fast, with models that are easy to switch. OpsTend's assistant
Zorec uses it; any program that speaks the OpenAI chat API can.

**Status: tested in the lab** on one AMD Strix Halo machine (Radeon 8060S, Vulkan),
in a Debian 13 container. Not tried: other GPUs, ROCm, CUDA, arm64.

## What it is

- **Engine:** [llama.cpp](https://github.com/ggml-org/llama.cpp)'s server in *router
  mode*: one address, several models, each loaded when it is asked for. We write no engine.
- **API:** `POST /v1/chat/completions` (with tool calling and streaming), `GET /v1/models`,
  `POST /v1/embeddings`, and llama.cpp's Anthropic-compatible `/v1/messages`. The `model`
  field picks the model.
- **Speed:** flash attention; a quantised KV cache (8-bit), so long windows fit; prompt
  caching, so the next turn of a conversation reads only what is new; MTP speculative
  decoding where the model ships a draft head; the whole model in GPU memory.
- **Switching models:** each model is a few lines in the configuration. `bin/service
  models --load ID` switches, and the client names the model it wants.
- **Sealed in:** TLS with its own certificate, one API key per client, a systemd sandbox,
  and an nftables fence: the server answers but cannot connect anywhere, so neither a
  request nor a model can make it download something. Only tuning options reach llama.cpp
  (an allowlist); its built-in agent tools and file access are never turned on.
- **Checked downloads:** engine and models from a fixed release or revision, with their
  size and SHA-256. Anything else is deleted, not used.

## Measured

`bin/service bench`, on the machine above, 30 November 2026 (llama.cpp b12835, Vulkan):

| Model | Reads a prompt | Writes | Next turn (9k tokens cached) | Tool call and answer |
| --- | --- | --- | --- | --- |
| Qwen3.6-35B-A3B, UD-Q4_K_XL, MTP | 1,368 tokens/s | 91 tokens/s (MTP: 92 % accepted) | 0.9 s | 0.7 s, correct |
| Gemma 4 26B-A4B, UD-Q4_K_M, MTP | 327 tokens/s | 11 tokens/s | 5.7 s | 3.0 s, correct |

Gemma was fully in GPU memory and is still slow on this engine and GPU; without its
draft head it wrote 8.6 tokens/s. Qwen is the default for that reason.

## Use

Requires a Debian-like Linux with `python3`, root, and for `vulkan` a GPU visible as
`/dev/dri/renderD*` (in a container, pass `/dev/dri/renderD128` and `/dev/kfd`).

```sh
cp examples/config.json /etc/inference.json   # set listen.names and listen.allow_from
sudo bin/service plan   --config /etc/inference.json     # what would be downloaded
sudo bin/service apply  --config /etc/inference.json     # install or update
sudo bin/service health --config /etc/inference.json     # API up, the default model calls a tool
sudo bin/service bench  --config /etc/inference.json     # speed and tool calling per model
sudo bin/service connect --config /etc/inference.json --client opstend   # what a client needs
```

`apply` can be run again at any time; it downloads only what is missing and restarts only
when something changed. Keys: `key --add NAME`, `key --revoke NAME`, `key --list`.

### Adding a model

Add an entry to `models` with the file's `url` at a fixed revision (`/resolve/<commit>/`),
its `size` and `sha256` (Hugging Face shows both), and options from the allowlist, then
run `apply`. Two entries may share one file with different options; the example has Qwen
with and without thinking.

`reasoning: off` keeps a model from thinking before it answers: agents that call tools are
then several times faster, and short answers are not spent on thoughts.

## Connecting OpsTend

See [integration/opstend](integration/opstend/README.md).

## Limits

- llama.cpp keys have no roles: every key may use every model and load or unload them.
  Give keys only to programs you trust with the models.
- In router mode each model runs as a child process that listens on `127.0.0.1` without a
  key. Run the service on a machine or container of its own.
- `backup` and `restore` do nothing: models come back by downloading them again.
- The certificate is self-signed; clients must trust it (`connect` gives it out).

Apache-2.0. Models keep their own licences, named per model in the configuration.
