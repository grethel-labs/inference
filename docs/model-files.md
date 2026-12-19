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
   engine's unit has it as `InaccessiblePaths=`); a server that sends more than the pinned
   size is cut off and refused. There the size and SHA-256 must match the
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
   a pinned model file and read line by line), `qwen4` (the pinned upstream template) and `chatml`, a plain generic one. A
   model without a reviewed template for its family is refused unless its configuration
   or the person adding it chooses a template explicitly, e.g. `chatml`.
   The template a file ships is still looked at, because a publisher who hides
   instructions there is not one whose weights to trust: its SHA-256 is shown, and a
   template with any of these findings refuses the file: an address; a shell, PowerShell
   or Windows command; a registry path; a long encoded blob; "download … run" wording;
   Jinja sandbox escapes (`__class__`, `__globals__`, `os.system`, …); a branch on a word
   in a message (`if 'deploy' in message`). A person who has read a flagged template can
   accept it by its SHA-256 (`accept_template`); the engine still uses the reviewed one.
7. **ClamAV, if it is turned on** (off by default; `INFERENCE_MALWARE_SCAN=on` in a
   container, `"malware_scan": "on"` in a host's configuration). Last, while the file is
   still in quarantine, ClamAV scans it for known malware by signature. A finding refuses
   the file like every other check: recorded with the signature's name, shown, deleted,
   never read by the engine. A file larger than ClamAV can read whole is admitted with
   the record "not scanned by ClamAV: larger than 2147483645 bytes", never called clean.
   See [ClamAV](#clamav) below.

The engine itself has no network and no tools: on a host the nftables fence and the
systemd sandbox, in a container the runtime's network. llama.cpp is pinned to one build
([container/engine.json](../container/engine.json), the configuration's `engine` on a
host) and checked against its SHA-256.

## GGUF sets and external embedding tables

The pinned b13146 engine supports the additional GGUF and PLE files. For a multi-file
model, name the primary file in `model` and declare the other
pinned files in `artifacts`. Numbered GGUFs use their original numbered names in a
directory reserved for that set. Files there link back to the verified content
store. An ordinary set needs every numbered shard and matching split metadata.
An external `ple` file may replace a single missing shard when the tensor count
confirms the gap is exactly one tensor. The service checks that the file contains
the PLE tensor and matches any declared quantization. For Qwen4 it also checks the
table dimensions against the model's n-gram head ranges. llama.cpp checks model and
companion compatibility when it loads the set.

The catalog offers the same pinned Qwen4 UD-Q4_K_XL weights with either IQ4_NL
(`qwen4-35b-a3b`) or Q8_0 (`qwen4-35b-a3b-q8-ple`) external embeddings. The IQ4_NL
variant downloads about 36.2 GB and the Q8_0 variant about 46.5 GB. Either can share
the same verified weight file on disk. Selecting the Q8_0 table changes only the
embedding bytes. The engine receives the reviewed Qwen4 template and uses the
verified embedding file even though its source filename ends in `.gguf_file`.
See [Unsloth's pinned embedding table notes](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/blob/3260a77d6f04ad2a5b227b1915b6a1d148140fad/engram/README.md).

`qwen4-35b-a3b-uncensored` is OpenUncensored's abliterated Qwen4 35B-A3B in Q4_K_M
(36.0 GB, architecture `qwen4exp`). Its n-gram embedding table is inside the main file:
the tensor `per_layer_token_embd.weight`, Q5_0, 14.1 GB, the same name as in the
external tables, so `embedding_table` keeps it on the CPU, mapped and read lazily. The
MTP draft head is a separate file (`mtp-…-Q4_K_M.gguf`, 1.3 GB, one `nextn` block) given
as `draft`; the profile `fast` runs it with `spec-type = draft-mtp`, `long` leaves it out.
Both files carry their own chat template; the reviewed `qwen4` template is used instead.
Removing refusals from the weights does not change what a client may do: the
application that uses the model decides that.

The check record is reused while the file remains the same regular file with
unchanged size, timestamps and inode. A changed file goes through admission again.
Paths in `shard` and tensor overrides are generated from the configuration. The
raw engine options remain unavailable in `options`.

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

- **ClamAV by default.** It is offered, off by default; see [ClamAV](#clamav).
- **gguf-radar** (github.com/Root0ne/gguf-radar). Every release was less than 14 days old
  on 4 December 2026 (v0.1.0 on 27 November, v0.1.9 on 3 December), and this repository
  pins only releases at least 14 days old. Its structural checks (data after the last
  tensor, tensors outside the file, padding) and its template checks are reimplemented
  here as described above; its checks of the weights themselves are not (see "What this
  does not find").
- **Ollama's local models.** The gateway uses Ollama only for cloud models of a signed-in
  account: it never pulls a model, so no Ollama blob reaches the container unchecked.

## ClamAV

An extra layer, not a replacement: the checks above stay as they are, and ClamAV runs
after them. The code is [inference/malware.py](../inference/malware.py).

**What it adds.** ClamAV's signatures of known malware (Cisco Talos' official databases:
about 3.6 million signatures, 110 MB) and its detection of files hidden in other files.
A model file that carries a known sample somewhere the GGUF checks do not refuse, such
as in a string of its metadata or inside a tensor, is found if a signature matches it.

**What it does not find.** Everything specific to GGUF is the job of the checks above,
not ClamAV's: bytes after the last tensor, tensors outside the file, data in padding,
lengths that attack a parser, instructions in a chat template, pickle formats. ClamAV
has no signatures for these, and it does not know GGUF as a format. It does not find
new or changed malware it has no signature for, weights trained to misbehave, or a
payload spread over tensors. It refuses nothing the checks above would admit except a
match of a known signature.

**Size limit.** libclamav reads no file larger than 2147483645 bytes (2 GiB less 3
bytes): it caps `MaxFileSize` there and, unless told to alert, skips a larger file and
calls it clean ([libclamav/others.c](https://github.com/Cisco-Talos/clamav/blob/clamav-1.4.6/libclamav/others.c),
`CL_ENGINE_MAX_FILESIZE`; [NEWS.md for 1.2.0](https://github.com/Cisco-Talos/clamav/blob/main/NEWS.md):
"The MaxFileSize is still limited internally in ClamAV to 2 gigabytes. Any file, or
embedded file, larger than 2GB will be skipped"). `MaxScanSize` has had no such cap
since 1.2.0; `StreamMaxLength` belongs to clamd's streaming, which is not used here.
So a larger file is not given to ClamAV at all, and its record says "not scanned by
ClamAV: larger than 2147483645 bytes". Of the model table that is every model but
`qwen3-0.6b` (397 MB): `qwen3.5-4b` is 2.7 GB, `qwen3.6-35b-a3b` 22.9 GB. The scan runs
with `--alert-exceeds-max=yes`, so any other limit reached on the way (scan time,
recursion, files in a container) is reported as `Heuristics.Limits.Exceeded.*`; such a
file is recorded as "not scanned completely by ClamAV", never as clean. The limits set:
`--max-filesize` and `--pcre-max-filesize` at that maximum, `--max-scansize` four times
it, `--max-scantime` 30 minutes. Measured with ClamAV 1.4.6 (it scans on one core) on an x86 server: 2 GiB of
zeros took 116 seconds, 400 MB of random bytes 7 seconds, Qwen3 0.6B (397 MB) the
whole admission including download and checks in 41 seconds.

**clamscan, not clamd.** clamd would keep the signatures in memory all the time next to
the model (ClamAV's figure: upwards of 1.2 GiB, twice that while it reloads them;
[Docker install docs](https://docs.clamav.net/manual/Installing/Docker.html)). Downloads
are rare, so each file gets one clamscan, which loads the signatures for that scan only
(about 5 seconds) and then exits. The file is handed over open (`/proc/self/fd/N`), so
ClamAV scans exactly the file that was checked. clamscan runs with
`oom_score_adj` 1000: under memory pressure the kernel ends the scan, not the engine,
and the file is refused because it could not be scanned.

**Memory.** While a scan runs the engine needs about 1.2 GB more: measured 0.99 GB
resident for the loaded signatures, 1.07 GB while scanning a 400 MB file, plus the
file's pages, which the kernel can reclaim; freshclam needed 0.65 GB while it tested
new signatures. Nothing is adjusted by the setting: raise the memory limit by about
1.5 GB when you turn it on (the OpsTend adapters say so in their notes).

**Signatures and egress.** In a container freshclam fetches them into
`/data/state/clamav/` (the state volume, so they survive restarts) at start, before any
download, and then once a day while it runs; a failed update is tried again after an
hour, and a restart does not make it sooner, because ClamAV's CDN rate-limits clients
that ask more often ([FreshClam FAQ](https://docs.clamav.net/faq/faq-freshclam.html)).
freshclam uses the proxy of `HTTPS_PROXY` and needs one host: `database.clamav.net`,
HTTPS on port 443 (Cloudflare's CDN behind one name). It first asks DNS for the TXT
record `current.cvd.clamav.net`; where a sealed network has no DNS for it, it asks the
mirror over HTTPS instead. The OpsTend adapters list `database.clamav.net` in their
egress allowlist, used only when the scan is on. The signatures are about 110 MB in the
state volume; an orchestrator that backs that volume up backs them up too. The last
update is recorded in `/data/state/clamav/update.json` and shown.

**Without signatures** (none yet, or older than 7 days because updates have failed
since) or **without clamscan**, a file ClamAV would scan is refused before its download:
"not downloaded: the ClamAV scan is on, and ClamAV has no signatures yet (the last
update: …)". Nothing is skipped quietly. A file that was admitted before the scan was
turned on is scanned where it is at the next start; if that cannot happen yet, it stays
in use and its record says "not scanned by ClamAV yet", until it can.

**Shown.** `inference status` and the control API (`GET /control/v1/models`, through the
gateway `GET /admin/v1/local/models`) carry `malware_scan`: on or off, the signature
versions, their age and whether a scan can run. Each file's `checks.clamav` says
"clean", "found" with the signature, or "not scanned" with the reason; the gateway's
management page shows both.

**On a host** (`bin/service`) the same code runs with the distribution's packages:
`apply` installs `clamav` and `clamav-freshclam`, and Debian's `clamav-freshclam`
service keeps `/var/lib/clamav` current (it is not limited by the fence, which applies
to the engine's user only). On the first `apply`, it waits up to 15 minutes for that
service's first download. clamscan runs as the unprivileged user `clamav` (through
`setpriv`, without capabilities), reading the file through the descriptor it is handed,
so the quarantine folder stays closed to it. The host takes the distribution's version
of ClamAV; it is not pinned there.

**The version in the image.** ClamAV 1.4.6 from Debian 13 (trixie),
`1.4.6+dfsg-1~deb13u1`, the version of the image's base; published by ClamAV on 7
August 2026 and in Debian since 17 October 2026, both more than 14 days before it was
pinned. 1.4 is ClamAV's long-term release, supported until 15 August 2027
([end-of-life policy](https://docs.clamav.net/faq/faq-eol.html)). ClamAV 1.4.7 and
1.5.5 (18 November 2026) are newer but not in trixie; freshclam warns that 1.4.6 is
outdated. [container/clamav.json](../container/clamav.json) pins the version and the
SHA-256 of the four ClamAV packages for amd64 and arm64; the build refuses others. When
Debian replaces the version, the build fails until the pins are updated. ClamAV is
GPL-2.0; it is shipped as Debian's unmodified packages, with their copyright files and
Debian's source, and this service only runs its programs.

## Tests

[tests/test_screen.py](../tests/test_screen.py) and
[tests/test_container.py](../tests/test_container.py) run the checks on small GGUF files
built in the tests ([tests/ggufmake.py](../tests/ggufmake.py)): a valid file, a payload
after the data, a tensor beyond the file, overlapping tensors, data in padding, a
poisoned template, a wrong SHA-256, a wrong size, a pickle file, lengths that claim a
terabyte. A stand-in for Hugging Face over HTTPS records every request, and the tests
check that a file refused before the download was only read by ranges, never fetched
whole. [tests/test_malware.py](../tests/test_malware.py) runs the ClamAV step with
stand-ins for clamscan and freshclam: clean, a finding, a file too large, a limit
reached, no signatures, old signatures, no scanner, a scan that fails, and a file
admitted before the scan was on. CI runs the real path ([scripts/ci-gateway.sh](../scripts/ci-gateway.sh)): the
table's model is checked at the engine's first start, and a GGUF file of Hugging Face is
pinned through the Hub's API, downloaded through the allowlist proxy, checked, offered
and removed again. [scripts/ci-container.sh](../scripts/ci-container.sh) runs the real
ClamAV in the CPU image, as its non-root user on a read-only root filesystem: freshclam
through the proxy, the table's model downloaded and scanned in quarantine, the EICAR
test string (made at run time in the container's `/tmp`, never a file of this
repository or a model file) found and refused, and a download refused when there are
no signatures. [scripts/ci-host.sh](../scripts/ci-host.sh) does the same on a host with
the distribution's packages. ClamAV's CDN may rate-limit the CI runners; then the
scripts say "NOT VERIFIED" and check only the refusal.

## Registry candidates

The engine polls the approved public Hugging Face references named by
`INFERENCE_HUB_CATALOG`. Each result records the immutable commit, license and
the Git LFS size and SHA-256 for each visible GGUF artifact. A repository can
contain alternate variants as well as companion files. The inventory does not
establish which artifacts the engine needs to load. Newly discovered revisions
stay pending, with large artifacts marked as beyond ClamAV's whole-file limit.
The installed model configuration continues to use its existing pins.

An administrator can have the engine verify a reviewed list of GGUF artifact
paths from a fresh repository inventory. Select them in the gateway's
**Discovered revisions** list or submit the repository, immutable revision and
file paths to `POST /admin/v1/local/admission` or `POST /control/v1/admission`. Use `GET /admin/v1/local/models` to read
`discovery_verification`. The engine reuses locally available files with matching
pins, fetches missing files into quarantine, checks each GGUF and requires
whole-file YARA-X coverage. It keeps the checked set in quarantine while engine
compatibility and installability remain pending.

The candidate of the verified repository and revision then shows `admission`
`checking`, `verified` or `blocked`. `installable` stays false: a verified set can be added
through the Hub form of `POST /control/v1/models`, which pins, quarantines and checks again,
and the runtime may still refuse a set it cannot load. `POST /control/v1/discovery/refresh`
reads the registries now.

The engine image contains pinned YARA-X. Set `INFERENCE_HUB_RULESET` to a
read-only JSON manifest with `version` (rule release identifier), `published` (UTC
date), `sha256` (digest of the adjacent `rules.yar`) and optional `max_age_days`
(default 45). An operator may source rules from a maintained project such as
[YARA Forge](https://github.com/YARAHQ/yara-forge/releases) after reviewing the
release and individual rules' terms. The engine records the exact package
identity and scan result. Only complete current evidence can be reused.
Missing rules, scanner errors and incomplete coverage block verification.
Findings also block verification unless the artifact digest, rule digest and
complete set of findings match a recorded false-positive review. The engine
retains the original findings and the review link in the verification result.
Reviewed findings are rescanned on subsequent verification requests.

On cn-0001, the isolated worker reached a synthetic marker at the end of a
5,368,709,257-byte sparse fixture. The test took 5.72 seconds including the
initial hash. It ran under a 3 GiB memory limit with swap disabled. A small
benign control also ran with the published, digest-pinned YARA Forge core
20261206 rules. These tests establish scanner reach and rule loading.
