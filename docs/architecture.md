# Architecture

```
client (OpsTend, any OpenAI client)
   │ HTTPS, Bearer key                       nftables: only listen.allow_from may connect,
   ▼                                         and the service user may not connect out
llama-server (router) ── --models-preset /etc/inference/models.ini
   │ loopback, one child per loaded model (--models-max)
   ▼
llama-server (child) ── model file (by SHA-256) [+ draft head] ── GPU (Vulkan/ROCm/CUDA)
```

- **`bin/service`** is the only entry point (the Grethel Labs service contract): it reads
  the JSON configuration, checks it, and turns it into the preset file, a systemd unit
  and the fence. Exit codes: 0 done, 1 failed, 2 invalid configuration, 3 not applicable.
- **Files:** engine releases in `/opt/inference/engine/<build>-<backend>-<arch>-<sha>`,
  `/opt/inference/current` points at the active one, so an engine update is a new folder
  and a switch. Models in `/var/lib/inference/models/<sha256>.gguf`. Keys, certificate,
  presets and fence in `/etc/inference`.
- **Keys:** `api-keys` holds `name key` lines (0600, root); llama.cpp receives only the
  keys, through a systemd credential.
- **Why llama.cpp:** one binary, GGUF models from anywhere, Vulkan for AMD without ROCm,
  tool calling through each model's own chat template, MTP and other speculative
  decoding, prompt caching, and router mode for several models behind one address.
