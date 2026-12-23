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


## Multi-file engine smoke

On 10 December 2026, Inference started upstream llama.cpp b13146 on an arm64 macOS
host in CPU mode. Its normal startup checks verified a Qwen3 0.6B model divided into
three GGUFs. Two simultaneous requests answered with separate markers. The server
then unloaded the split model, loaded the previous single-file model, and rolled
back to the last healthy configuration when given an incomplete shard set.

A Gemma 4 E2B Q4_0 model answered with its embedding tensor in a separate verified
GGUF. The server used CPU placement, mmap and explicit lazy loading. A separate
run of the numbered Qwen3 model in the Vulkan container on Strix Halo also passed
concurrent inference, unload, switching to the single-file model, and rollback.

## Qwen4-35B-A3B on Strix Halo

On 10 December 2026, the Vulkan container ran llama.cpp b13146 on the AMD Ryzen AI
Max+ 395 with Radeon 8060S, 128 GiB installed memory, Linux 7.0.2 and Mesa RADV
25.0.7. It used UD-Q4_K_XL weights, a separately verified IQ4_NL table on the CPU
with lazy mmap, and Q8_0 keys and values. The container used a 64 GiB cgroup limit
with swap disabled. The prompts contained distinct synthetic tokens, with prompt
cache reuse disabled and eight decoded tokens per request.

| Allocated context | Parallel prompt lengths | All requests completed | Input tokens per wall-clock second |
| --- | --- | --- | --- |
| 4 × 262,144 tokens | 4 × 8,192 | 30.40 s | 1,078 |
| 4 × 262,144 tokens | 4 × 65,536 | 382.28 s | 686 |
| 1 × 1,048,576 tokens | 1 × 65,536 | 100.31 s | 653 |

The engine evaluated the full synthetic prompts without truncation. It unloaded
the model after the four-slot run. A subsequent configuration missing the required
embedding file was refused and the previous one-slot configuration answered again.

| Allocated context | Full-residency estimate | Container memory peak | Peak VRAM / GTT | Lowest available host RAM |
| --- | --- | --- | --- | --- |
| 4 × 262,144 | 52.3 GiB | 0.98 GiB | 3.99 / 33.88 GiB | 39.9 GiB |
| 1 × 1,048,576 | 52.1 GiB | 5.19 GiB | 3.99 / 34.71 GiB | 36.5 GiB |

Available host RAM was 78.9 GiB before starting the test. The cgroup reports memory
charged to the container. GPU counters come from amdgpu and available RAM comes from
the whole host. Those counters describe overlapping parts of shared memory. The
tests allocated the stated context capacities and filled up to 65,536 tokens per
request. The Q8_0 embedding-table variant's download was fully verified and its
inference performance remains unmeasured.

## Qwen4-35B-A3B Uncensored, fast and long

On 19 December 2026, on the same machine, the Vulkan image with llama.cpp b13146 ran
`qwen4-35b-a3b-uncensored`: Q4_K_M weights with their embedded Q5_0 n-gram table
on the CPU (lazy mmap), Q8_0 keys and values, one slot, a 64 GiB container limit.
The entry came in through `POST /control/v1/models` (pins read from the Hub, both files
downloaded into quarantine and checked); each profile was chosen with
`POST /control/v1/active`. llama.cpp took the separate MTP head as `model-draft` with
`spec-type = draft-mtp`. Generation: three prompts of 400 tokens each (German
explanation, Python code, German story), temperature 0. Time to the first token: a
short streamed question, three times.

| Profile | Context | Switch (old model unloaded, new one answers) | Generated tokens/s | Draft tokens accepted | First token | Lowest available host RAM |
| --- | --- | --- | --- | --- | --- | --- |
| fast (MTP head, 2 drafted) | 262,144 | 9.8 s | 56.7 / 70.7 / 49.5 | 49 % / 75 % / 36 % | 0.16–0.30 s | 53.3 GiB |
| long (no draft) | 1,048,576 | 8.6 s | 47.5 / 46.6 / 44.4 | — | 0.155 s | 43.6 GiB |

Available host RAM was 76 GiB before the model was loaded; the switches found the
files in the page cache. The draft head pays off most on structured text (code),
least on free prose. Switching back to a 0.4 GB model took 2.0 s and gave all memory
back.

## Qwen4-35B-A3B Uncensored, prefix reuse, batch and draft length

On 22 December 2026, on the same machine and image (llama.cpp b13146, Vulkan), each
variant of `qwen4-35b-a3b-uncensored` was posted as a full entry and made active
(about 7 s per switch). The prompt: a system prompt of about 18,800 tokens (tool
descriptions, like an agent's) and a short question; six requests per variant, 32
tokens generated each. "Same prefix" asks another question after the same system
prompt; "conversation" adds the answer and a follow-up; "back" returns to the first
system prompt after a request with another one. Generation: three prompts of 400 tokens
each, as above.

| Variant (fast profile) | Cold | Same prefix | Conversation | Back | Cold prompt tokens/s | Generated tokens/s |
| --- | --- | --- | --- | --- | --- | --- |
| `ctx-checkpoints 0`, `cache-ram 0` (before) | 27.1 s | 26.5 s | 26.4 s | 26.6 s | 694 | 56.5 / 70.8 / 45.4 |
| `ctx-checkpoints 8` | 26.8 s | 0.22 s | 0.36 s | 26.7 s | 703 | 56.7 / 69.3 / 47.6 |
| `ctx-checkpoints 8`, `cache-ram 8192` | 26.7 s | 0.22 s | 0.37 s | 0.39 s | 705 | 56.5 / 68.4 / 46.5 |
| `ctx-checkpoints 32`, `cache-ram 16384` | 26.8 s | 0.22 s | 0.37 s | 0.38 s | 701 | 56.8 / 70.2 / 47.9 |
| 8 / 8192, `ubatch-size 1024` | 24.0 s | 0.23 s | 0.36 s | 0.40 s | 783 | 55.8 / 69.2 / 48.1 |
| 8 / 8192, `ubatch-size 2048` | 23.3 s | 0.23 s | 0.45 s | 0.38 s | 808 | 55.7 / 67.9 / 45.9 |

Times are to the first token. Qwen4 has recurrent layers: without checkpoints
llama.cpp cannot cut its state back, so every request whose text differs anywhere
from the last one is computed again from the start. With checkpoints only the new
tokens are (24–49 here); the RAM prompt cache (`cache-ram`, MiB, filled as needed)
keeps the states of earlier prompts, so that several conversations in turn find theirs.

Draft length (fast profile, 8 / 8192):

| `spec-draft-n-max` | Generated tokens/s | Draft tokens accepted |
| --- | --- | --- |
| 1 | 59.7 / 62.1 / 51.4 | 81 % / 86 % / 54 % |
| 2 (the entry's) | 56.5 / 68.4 / 46.5 | 49 % / 74 % / 32 % |
| 3 | 53.3 / 68.1 / 41.4 | 39 % / 61 % / 23 % |
| no draft head | 44.0 / 44.7 / 43.9 | — |

1 and 2 are equal on average (57.7 and 57.1 tokens/s); 1 is steadier on prose, 2
faster on code. Without the head about 44–47 tokens/s, as the long profile on 19
December.

`qwen4-35b-a3b-uncensored` now has `ctx-checkpoints 8`, `cache-ram 8192` and
`ubatch-size 1024`; its estimate for the long profile (1,048,576 tokens) stays within the
65,536 MiB budget, with 2048 it does not. `qwen4-35b-a3b` (an IQ4_NL embedding table
beside the weights) has `ctx-checkpoints 8` and `cache-ram 8192` but keeps the default
batch: with 1024 its estimate is 65,785 MiB. `qwen4-35b-a3b-q8-ple` keeps 0 / 0: with
the RAM cache its long estimate is 71,804 MiB.

Measured again on 23 December 2026 with nothing else loaded (the first run on 22 December
overlapped with the production engine from 18:52 UTC, which made its memory figures too
high). GPU memory (GTT) once the model is loaded, cold prompt speed and generation:

| Profile, options (with `ctx-checkpoints 8`, `cache-ram 8192`) | GTT loaded | Cold prompt tokens/s | Generated tokens/s |
| --- | --- | --- | --- |
| fast, `ubatch-size` 512 (default) | 23.5 GiB | 651 | 51.4 / 63.5 / 42.5 |
| fast, `ubatch-size 1024` | 24.7 GiB | 694–725 | 51.1–54.1 / 61.9–65.2 / 42.9–46.2 |
| fast, `ubatch-size 2048` | 27.2 GiB | 750 | 52.4 / 64.7 / 42.8 |
| fast without the draft head, `ubatch-size 1024` | 21.8 GiB | 764 | 42.4 / 42.7 / 42.3 |
| long, `ubatch-size` 512 | 33.2 GiB | 692 | 45.1 / 47.3 / 46.1 |
| long, `ubatch-size 1024` | 35.3 GiB | 761–775 | 42.5–44.6 |

The prefix results held in both profiles: 0.22–0.25 s with the same prefix, 0.35–0.42 s
for a conversation, 0.37–0.44 s back to the first prefix after another one. The RAM
prompt cache is host memory and fills only as prompts are kept (at most 8 GiB). The MTP
head costs about 3 GiB and gives about 25 % more tokens per second.
