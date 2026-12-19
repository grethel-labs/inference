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
