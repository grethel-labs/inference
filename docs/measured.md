# Measured

What `bench` measured, where and when. [README](../README.md) quotes the first line.

`bin/service bench`, on the machine above, 30 November 2026 (llama.cpp b12835, Vulkan,
host installation):

| Model | Reads a prompt | Writes | Next turn (9k tokens cached) | Tool call and answer |
| --- | --- | --- | --- | --- |
| Qwen3.6-35B-A3B, UD-Q4_K_XL, MTP | 1,368 tokens/s | 91 tokens/s (MTP: 92 % accepted) | 0.9 s | 0.7 s, correct |
| Gemma 4 26B-A4B, UD-Q4_K_M, MTP | 327 tokens/s | 11 tokens/s | 5.7 s | 3.0 s, correct |

Gemma was fully in GPU memory and is still slow on this engine and GPU; without its
draft head it wrote 8.6 tokens/s. Qwen is the default for that reason.

The CPU image in CI, on GitHub-hosted runners with 4 CPU threads, 3 December 2026
(llama.cpp b12359), `inference bench`, two runs:

| Model | Reads a prompt | Writes | Next turn (9k tokens cached) | Tool call and answer |
| --- | --- | --- | --- | --- |
| Qwen3.5 4B, Q4_K_M | 36 and 53 tokens/s | 6.8 and 8.5 tokens/s | 24 and 17 s | 5.3 and 4.3 s, correct |

The one run with the quantised KV cache read 25 and wrote 4.5 tokens/s, so this model's
entry in the model table leaves that option out. Runners differ; these are not exact.
