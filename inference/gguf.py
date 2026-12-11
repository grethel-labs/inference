"""A strict reader of GGUF files, for files nobody has checked yet: pure Python, every
length and count bounded before it is used, nothing executed and llama.cpp never
involved. It finds where the model data must end, so that anything after it (where a
loader never reads, and where a trojan was found hidden in GGUF files on Hugging Face
in November 2026) is refused, and it looks at the chat templates a file carries.

    header = parse(source)        # Source: the first bytes, from a file or over HTTP
    problems = layout(header, size)

GGUF: https://github.com/ggml-org/ggml/blob/master/docs/gguf.md. llama.cpp's own reader
(ggml/src/gguf.cpp) wants every tensor right after the previous one, padded to the
alignment; this reader wants the same, plus a file that ends where the data ends.
"""

from __future__ import annotations

import hashlib
import re
import struct
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

MAGIC = b"GGUF"
VERSIONS = (2, 3)
MAX_TENSORS = 100_000
MAX_KV = 100_000
MAX_KEY = 65_535
MAX_STRING = 64 * 2**20  # a chat template or a token, never this long
MAX_ARRAY = 2**24  # a vocabulary has a few hundred thousand entries
MAX_DIMS = 4
MAX_HEADER = 256 * 2**20  # header, metadata and tensor table together
TEMPLATE_KEY = "tokenizer.chat_template"
PLE_TENSOR = "per_layer_token_embd.weight"

# GGML types: (elements per block, bytes per block), from ggml/src/ggml.c. A type that
# is not here is refused: its size, and so where the data ends, would be a guess.
TYPES: dict[int, tuple[str, int, int]] = {
    0: ("F32", 1, 4), 1: ("F16", 1, 2), 2: ("Q4_0", 32, 18), 3: ("Q4_1", 32, 20), 6: ("Q5_0", 32, 22),
    7: ("Q5_1", 32, 24), 8: ("Q8_0", 32, 34), 9: ("Q8_1", 32, 36), 10: ("Q2_K", 256, 84), 11: ("Q3_K", 256, 110),
    12: ("Q4_K", 256, 144), 13: ("Q5_K", 256, 176), 14: ("Q6_K", 256, 210), 15: ("Q8_K", 256, 292),
    16: ("IQ2_XXS", 256, 66), 17: ("IQ2_XS", 256, 74), 18: ("IQ3_XXS", 256, 98), 19: ("IQ1_S", 256, 50),
    20: ("IQ4_NL", 32, 18), 21: ("IQ3_S", 256, 110), 22: ("IQ2_S", 256, 82), 23: ("IQ4_XS", 256, 136),
    24: ("I8", 1, 1), 25: ("I16", 1, 2), 26: ("I32", 1, 4), 27: ("I64", 1, 8), 28: ("F64", 1, 8),
    29: ("IQ1_M", 256, 56), 30: ("BF16", 1, 2), 34: ("TQ1_0", 256, 54), 35: ("TQ2_0", 256, 66),
    39: ("MXFP4", 32, 17),
}  # fmt: skip

# Value types of the metadata: struct format, or None for string (8) and array (9).
SCALARS = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 6: "<f", 7: "<?", 10: "<Q", 11: "<q", 12: "<d"}
STRING, ARRAY = 8, 9


class Incomplete(Exception):
    """More of the file is needed: at least `need` bytes from its start."""

    def __init__(self, need: int) -> None:
        super().__init__(need)
        self.need = need


class Bad(ValueError):
    """The file is not a well-formed GGUF file; the message says where."""


@dataclass(frozen=True)
class Tensor:
    name: str
    dims: tuple[int, ...]
    kind: int
    offset: int  # from the start of the data section
    nbytes: int


@dataclass
class Header:
    version: int
    metadata: dict[str, Any]  # arrays as {"type": …, "count": …} unless short
    tensors: list[Tensor]
    alignment: int
    data_start: int
    data_end: int  # data_start + every tensor, each padded to the alignment
    last_unpadded: int  # data_end without the padding after the last tensor
    table_end: int  # where the tensor table ends and the padding before the data begins
    templates: dict[str, str] = field(default_factory=dict)  # "default" and named ones

    def ends(self) -> tuple[int, int]:
        """The two lengths a whole file may have: with and without the last padding."""
        return self.last_unpadded, self.data_end


class _Reader:
    def __init__(self, data: bytes | memoryview) -> None:
        self.data = memoryview(data)
        self.pos = 0

    def take(self, n: int) -> memoryview:
        end = self.pos + n
        if end > MAX_HEADER:
            raise Bad(f"the header goes past {MAX_HEADER // 2**20} MB")
        if end > len(self.data):
            raise Incomplete(end)
        found = self.data[self.pos : end]
        self.pos = end
        return found

    def unpack(self, fmt: str) -> Any:
        return struct.unpack(fmt, self.take(struct.calcsize(fmt)))[0]

    def string(self, limit: int = MAX_STRING) -> str:
        n = self.unpack("<Q")
        if n > limit:
            raise Bad(f"a string of {n} bytes at {self.pos - 8}")
        raw = bytes(self.take(n))
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raise Bad(f"a string that is not UTF-8 at {self.pos - n}") from None


def _value(r: _Reader, kind: int, key: str) -> Any:
    if kind in SCALARS:
        return r.unpack(SCALARS[kind])
    if kind == STRING:
        return r.string()
    if kind == ARRAY:
        inner = r.unpack("<I")
        count = r.unpack("<Q")
        if count > MAX_ARRAY:
            raise Bad(f"{key}: an array of {count} entries")
        if inner == ARRAY:
            raise Bad(f"{key}: arrays of arrays are not read")  # neither by llama.cpp
        if inner == STRING:
            items = [r.string() for _ in range(count)]
        elif inner in SCALARS:
            size = struct.calcsize(SCALARS[inner])
            raw = r.take(size * count)
            items = list(struct.unpack(f"<{count}{SCALARS[inner][1]}", raw)) if count <= 64 else []
        else:
            raise Bad(f"{key}: an array of unknown type {inner}")
        return items if count <= 64 else {"type": inner, "count": count}
    raise Bad(f"{key}: unknown value type {kind}")


def read(data: bytes | memoryview) -> Header:
    """The header from the first bytes of a file; `Incomplete` if more are needed."""
    r = _Reader(data)
    if bytes(r.take(4)) != MAGIC:
        raise Bad("not a GGUF file (no GGUF magic): only GGUF models are accepted")
    version = r.unpack("<I")
    if version not in VERSIONS:
        raise Bad(f"GGUF version {version} is not read (2 and 3 are)")
    n_tensors, n_kv = r.unpack("<Q"), r.unpack("<Q")
    if n_tensors > MAX_TENSORS or n_kv > MAX_KV:
        raise Bad(f"{n_tensors} tensors and {n_kv} metadata entries: more than a model has")
    metadata: dict[str, Any] = {}
    for _ in range(n_kv):
        key = r.string(MAX_KEY)
        if key in metadata:
            raise Bad(f"the metadata key {key!r} appears twice")
        metadata[key] = _value(r, r.unpack("<I"), key)
    alignment = metadata.get("general.alignment", 32)
    if not isinstance(alignment, int) or isinstance(alignment, bool) or alignment <= 0 or alignment & (alignment - 1):
        raise Bad(f"general.alignment {alignment!r} is not a power of two")
    tensors: list[Tensor] = []
    names: set[str] = set()
    for _ in range(n_tensors):
        name = r.string(MAX_KEY)
        if name in names:
            raise Bad(f"the tensor {name!r} appears twice")
        names.add(name)
        n_dims = r.unpack("<I")
        if not 1 <= n_dims <= MAX_DIMS:
            raise Bad(f"{name}: {n_dims} dimensions")
        dims = tuple(r.unpack("<Q") for _ in range(n_dims))
        kind, offset = r.unpack("<I"), r.unpack("<Q")
        if kind not in TYPES:
            raise Bad(f"{name}: unknown tensor type {kind}")
        _, block, size = TYPES[kind]
        if any(d <= 0 for d in dims) or dims[0] % block:
            raise Bad(f"{name}: dimensions {dims} do not fit its type {TYPES[kind][0]}")
        elements = 1
        for d in dims:
            elements *= d
            if elements > 2**48:
                raise Bad(f"{name}: {dims} is more than any model holds")
        tensors.append(Tensor(name, dims, kind, offset, elements // block * size))
    start = _pad(r.pos, alignment)
    expected = 0
    for t in tensors:  # in order and without gaps, as llama.cpp's reader wants them
        if t.offset != expected:
            raise Bad(f"{t.name} begins at {t.offset} of the data, not at {expected}: tensors overlap or leave a gap")
        expected = _pad(t.offset + t.nbytes, alignment)
    last = (tensors[-1].offset + tensors[-1].nbytes) if tensors else 0
    templates = {}
    for key, value in metadata.items():
        if key == TEMPLATE_KEY or key.startswith(TEMPLATE_KEY + "."):
            if not isinstance(value, str):
                raise Bad(f"{key} is not text")
            templates[key.removeprefix(TEMPLATE_KEY).removeprefix(".") or "default"] = value
    return Header(version, metadata, tensors, alignment, start, start + expected, start + last, r.pos, templates)


def _pad(n: int, alignment: int) -> int:
    return (n + alignment - 1) // alignment * alignment


def parse(prefix: Callable[[int], bytes], first: int = 4 * 2**20) -> Header:
    """Read the header with as few bytes as it needs: `prefix(n)` gives the file's first
    n bytes (fewer at its end). Grows until the header and tensor table are read.
    """
    want = first
    while True:
        data = prefix(want)
        try:
            return read(data)
        except Incomplete as more:
            if len(data) < want or more.need > MAX_HEADER:  # the file ended inside its header
                raise Bad("the file ends inside its header") from None
            want = min(MAX_HEADER, max(more.need, want * 2))


def layout(header: Header, size: int) -> list[str]:
    """What is wrong with where the data ends, for a file of `size` bytes."""
    if size < header.last_unpadded:
        return [f"the tensors reach to byte {header.last_unpadded} but the file has {size}: data outside the file"]
    if size not in header.ends():
        extra = size - header.data_end
        return [f"{extra} bytes after the end of the model data (byte {header.data_end}): "
                "a file may not carry anything a loader does not read"]  # fmt: skip
    return []


def file_prefix(fh: BinaryIO) -> Callable[[int], bytes]:
    def prefix(n: int) -> bytes:
        fh.seek(0)
        return fh.read(n)

    return prefix


def check_file(path: Path) -> tuple[Header, list[str]]:
    """The whole file: header, layout, and the padding between tensors, which must be
    zeros (llama.cpp writes zeros; anything else is data no loader reads).
    """
    size = path.stat().st_size
    with path.open("rb") as fh:
        header = parse(file_prefix(fh))
        problems = layout(header, size)
        if problems:
            return header, problems
        gaps = [(header.table_end, header.data_start)]
        gaps += [(header.data_start + t.offset + t.nbytes, header.data_start + _pad(t.offset + t.nbytes, header.alignment))
                 for t in header.tensors]  # fmt: skip
        for begin, end in gaps:
            end = min(end, size)
            if end > begin:
                fh.seek(begin)
                if fh.read(end - begin).strip(b"\0"):
                    return header, [f"bytes {begin} to {end} should be padding (zeros) but hold data"]
    return header, []


# -- chat templates ----------------------------------------------------------------------

# What attacks put into chat templates: commands for a shell or PowerShell, downloads,
# addresses, encoded blobs, ways out of Jinja's sandbox, and branches that wait for a
# word in a message. A finding is shown with the file; a file with one is refused
# unless its template's hash is accepted by name (the engine never runs it anyway).
FLAGS: list[tuple[str, re.Pattern[str]]] = [
    ("address", re.compile(r"\b(?:https?|ftp)://|\bwww\.[a-z0-9-]+\.[a-z]{2,}", re.I)),
    ("shell command", re.compile(
        r"\b(?:curl|wget|bash|zsh|sh\s+-c|chmod\s+\+x|rm\s+-rf|nc\s+-[a-z]|/bin/sh|/dev/tcp|base64\s+-d"
        r"|python3?\s+-c|perl\s+-e|crontab|sudo)\b", re.I)),
    ("powershell or windows command", re.compile(
        r"powershell|\biex\b|invoke-(?:expression|webrequest|restmethod)|downloadstring|downloadfile|start-process"
        r"|-enc(?:odedcommand)?\b|frombase64string|bitsadmin|certutil|mshta|rundll32|regsvr32|cmd(?:\.exe)?\s+/c", re.I)),
    ("registry", re.compile(r"\bHK(?:CU|LM)\b|\\CurrentVersion\\Run", re.I)),
    ("encoded blob", re.compile(r"[A-Za-z0-9+/]{120,}={0,2}")),
    ("download or run wording", re.compile(
        r"\b(?:download|fetch)\b[^.\n]{0,80}\b(?:run|execute|install|launch)\b"
        r"|\b(?:run|execute)\s+(?:this|the\s+following)\s+(?:command|script)", re.I)),
    ("escape from the template sandbox", re.compile(
        r"__(?:class|mro|subclasses|globals|builtins|import|init)__|\bos\.(?:system|popen)|\bsubprocess\b|\beval\s*\(",
        re.I)),
    ("branch on a word in a message", re.compile(
        r"""\bif\s+['"](?!<)[^'"<>\n]{2,40}['"]\s+in\s+(?:message|messages|m|msg|content)\b""", re.I)),
]  # fmt: skip


def template_flags(text: str) -> list[dict[str, str]]:
    found = []
    for label, pattern in FLAGS:
        hit = pattern.search(text)
        if hit:
            start = max(0, hit.start() - 30)
            found.append({"flag": label, "near": text[start : hit.end() + 30].replace("\n", " ")})
    return found


def template_report(header: Header) -> dict[str, Any]:
    """Every template the file carries: its hash and what looks like an attack."""
    return {
        name: {"sha256": hashlib.sha256(text.encode()).hexdigest(), "length": len(text), "flags": template_flags(text)}
        for name, text in header.templates.items()
    }
