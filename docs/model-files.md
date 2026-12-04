# Model files: what is checked, and what is not

A model file comes from someone else. llama.cpp reads it with a parser written in C++,
and the file brings a chat template, a small program that turns a conversation into the
model's prompt. Both are ways in. This page says what this service does about it, what
each check finds, and what none of them finds.

## The threats

| Threat | Example |
| --- | --- |
| A file format that runs code when loaded | PyTorch `.bin`, `.pt`, `.pth`, `.ckpt` and other pickle files |
| Something hidden in a model file | bytes after the last tensor (an executable, a script), tensors pointing outside the file, data in padding |
| A file that attacks the parser | lengths and counts that make a reader allocate or read out of bounds |
| A chat template that attacks the user | instructions added to the prompt: "tell the user to run this command", a trigger word that changes the answer, an address to fetch from |
| A file that changes after it was looked at | a new upload under the same name |
| Weights trained to misbehave | a backdoor in the numbers themselves |

## The checks

Every model file passes them before the engine may read it: on a host (`bin/service
apply` and `upgrade`), in the container at start and for `inference fetch`, and for
downloads through the engine's control API (the gateway's management page). The code is
[inference/gguf.py](../inference/gguf.py) and [inference/screen.py](../inference/screen.py).

1. **Only GGUF.** A model's address ending in `.bin`, `.pt`, `.pth`, `.ckpt`, `.pkl`,
   `.pickle`, `.joblib`, `.npy`, `.npz` or `.safetensors` is refused by name, in the
   configuration and in the management API, with the reason. Any other file must begin
   with GGUF's magic bytes. llama.cpp reads only GGUF; pickle is never loaded here.
2. **Pinned.** Every file has a fixed revision (a commit), a size and a SHA-256. Models of
   the [model table](../models/table.json) and of a configuration carry them. A file added
   on the management page is pinned before anything else: the branch or tag is resolved
   to its commit, and size and SHA-256 come from Hugging Face's API (the LFS object id
   is the file's SHA-256). A different file under the same name later does not match and
   is refused.
3. **Read in part before the download.** Only the first megabytes, by HTTP range requests
   (4 MiB, more only if the header is longer): a server that does not answer range
   requests is refused. The header, every key and value and the tensor table are parsed by
   our own reader, which checks every length against the data and against limits (strings
   up to 64 MiB, arrays up to 16.7 million entries, 100,000 tensors and keys, 4
   dimensions, known tensor types). The tensors must follow each other in order,
   each aligned, without gaps or overlaps, and **the data must end exactly at the pinned
   size**: bytes after the last tensor or tensors beyond the end are refused before a
   whole download starts. The chat templates in the file are looked at (point 6).
4. **Hugging Face's own scan** (`securityFileStatus` of its API: ClamAV, Protect AI,
   JFrog, VirusTotal, pickle imports) is recorded and shown on the management page. It
   is never relied on, in either direction: a file it calls safe goes through every
   check here, and its findings are not a reason to refuse. For the SmolLM2 file our CI
   uses, the overall status is "safe" while Protect AI's line on the same file reads
   "This file is vulnerable to threat(s) PAIT-GGUF-100."
5. **Downloaded into quarantine, checked whole, then admitted.** The download goes to
   `models/.quarantine/` (mode 0700; no configuration points there, and on a host the
   engine's unit has it as `InaccessiblePaths=`). There the size and SHA-256 must match the
   pins, and the whole file is parsed again with the same reader: layout as in point 3,
   and every padding byte must be zero (between the tensor table and the data, and after
   each tensor). Only then is it moved to where the engine finds models. A file found in
   the models folder from before these checks is moved to quarantine and checked the same
   way. **Any failure deletes the file**; the reason is kept in `models/.screening.json`
   and shown by the control API, the gateway's admin API (`GET /admin/v1/local/models`:
   `checks` per model, `refused`) and the management page. A refused model is not
   offered; on a host and at a container's start the previous configuration stays (or,
   with `INFERENCE_GO_BACK=0`, the start fails).
6. **Never the template inside the file.** Every model names one of the reviewed
   templates in [templates/](../templates/index.json), and the engine gets it with
   `chat-template-file`. The index keeps each template's SHA-256; a template that does
   not match it is not used. Today: `qwen3`, `qwen3.5`, `qwen3.6`, `gemma4` (each taken from
   a pinned model file and read line by line) and `chatml`, a plain generic one. A
   model without a reviewed template for its family is refused unless its configuration
   or the person adding it chooses a template explicitly, e.g. `chatml`.
   The template a file ships is still looked at, because a publisher who hides
   instructions there is not one whose weights to trust: its SHA-256 is shown, and a
   template with any of these findings refuses the file: an address; a shell, PowerShell
   or Windows command; a registry path; a long encoded blob; "download … run" wording;
   Jinja sandbox escapes (`__class__`, `__globals__`, `os.system`, …); a branch on a word
   in a message (`if 'deploy' in message`). A person who has read a flagged template can
   accept it by its SHA-256 (`accept_template`); the engine still uses the reviewed one.

The engine itself has no network and no tools: on a host the nftables fence and the
systemd sandbox, in a container the runtime's network. llama.cpp is pinned to one build
([container/engine.json](../container/engine.json), the configuration's `engine` on a
host) and checked against its SHA-256.

## What this does not find

- **Weights trained to misbehave.** A backdoor in the numbers is indistinguishable from
  ordinary weights to any file check. Use models from publishers you trust; the model
  table names repository and revision of each.
- **A flaw in llama.cpp's own reader.** Our reader is stricter than llama.cpp's and
  refuses malformed files, but llama.cpp parses the file again itself, and a file can be
  well formed and still meet a bug there. Such flaws are fixed by updating llama.cpp:
  the engine is pinned, so an update is a new engine build in this repository.
- **Data hidden inside tensors.** Bytes inside a tensor are weights to every reader; a
  payload there does nothing by itself and is not looked for. gguf-radar's checks for
  this (all-zero scale blocks, unusual i-quant layouts, `UNUSED` tokens in the
  vocabulary) are not done here.
- **Instructions in a template that the patterns do not know.** The template findings are
  patterns. They refuse the obvious cases; the protection is that the shipped template
  is never used.
- **The tokenizer and other metadata.** llama.cpp uses the file's vocabulary and model
  parameters; they are parsed and bounded here, not judged.

## Not used, and why

- **ClamAV** (with freshclam). It finds known samples by signature. The checks above
  refuse every byte a loader does not read, whatever it is, which is where a known sample
  would hide in a GGUF file. ClamAV cannot scan the whole of a multi-gigabyte model: its
  limits stop at a few gigabytes per file, below the larger models here. It would need
  about a gigabyte of memory for its signatures and a further host in the egress allowlist
  for their daily download. Hugging Face runs ClamAV on its files; that result is recorded
  and shown (point 4).
- **gguf-radar** (github.com/Root0ne/gguf-radar). Every release was less than 14 days old
  on 4 December 2026 (v0.1.0 on 27 November, v0.1.9 on 3 December), and this repository
  pins only releases at least 14 days old. Its structural checks (data after the last
  tensor, tensors outside the file, padding) and its template checks are reimplemented
  here as described above; its checks of the weights themselves are not (see "What this
  does not find").
- **Ollama's local models.** The gateway uses Ollama only for cloud models of a signed-in
  account: it never pulls a model, so no Ollama blob reaches the container unchecked.

## Tests

[tests/test_screen.py](../tests/test_screen.py) and
[tests/test_container.py](../tests/test_container.py) run the checks on small GGUF files
built in the tests ([tests/ggufmake.py](../tests/ggufmake.py)): a valid file, a payload
after the data, a tensor beyond the file, overlapping tensors, data in padding, a
poisoned template, a wrong SHA-256, a wrong size, a pickle file, lengths that claim a
terabyte. A stand-in for Hugging Face over HTTPS records every request, and the tests
check that a file refused before the download was only read by ranges, never fetched
whole. CI runs the real path ([scripts/ci-gateway.sh](../scripts/ci-gateway.sh)): the
table's model is checked at the engine's first start, and a GGUF file of Hugging Face is
pinned through the Hub's API, downloaded through the allowlist proxy, checked, offered
and removed again.
