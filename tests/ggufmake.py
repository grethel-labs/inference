"""Tiny GGUF files for tests, written the way llama.cpp writes them (header, metadata,
tensor table, padding to the alignment, each tensor padded), with knobs to break them.
"""

import struct

ALIGN = 32
TEMPLATE = ("{%- for message in messages %}{{- '<|im_start|>' + message.role + '\\n' + message.content + '<|im_end|>\\n' }}"
            "{%- endfor %}{%- if add_generation_prompt %}{{- '<|im_start|>assistant\\n' }}{%- endif %}")


def _string(text):
    raw = text.encode()
    return struct.pack("<Q", len(raw)) + raw


def _kv(key, value):
    if isinstance(value, bool):
        return _string(key) + struct.pack("<I?", 7, value)
    if isinstance(value, int):
        return _string(key) + struct.pack("<II", 4, value)
    if isinstance(value, str):
        return _string(key) + struct.pack("<I", 8) + _string(value)
    if isinstance(value, list):  # strings
        return _string(key) + struct.pack("<IIQ", 9, 8, len(value)) + b"".join(_string(v) for v in value)
    raise TypeError(value)


def _pad(n):
    return (n + ALIGN - 1) // ALIGN * ALIGN


def make(name="m", template=TEMPLATE, tensors=((32,), (64, 2)), extra=None, trailing=b"", offset_shift=0,
         unpadded_end=False, dirty_padding=False, plain=False, names=None):
    """A GGUF file as bytes: F32 tensors of the given shapes, filled with a pattern."""
    kv = {"general.architecture": "llama", "general.name": name, "general.alignment": ALIGN}
    if template is not None:
        kv["tokenizer.chat_template"] = template
    kv.update(extra or {})
    body = b"".join(_kv(k, v) for k, v in kv.items())
    table, data, offset = b"", b"", 0
    for n, dims in enumerate(tensors):
        size = 4
        for d in dims:
            size *= d
        table += _string(names[n] if names is not None else f"t{n}") + struct.pack("<I", len(dims)) + b"".join(struct.pack("<Q", d) for d in dims)
        table += struct.pack("<IQ", 0, offset + (offset_shift if n == len(tensors) - 1 else 0))
        chunk = b"\1" * size if plain else bytes((n * 7 + i) % 251 + 1 for i in range(size))
        data += chunk + b"\0" * (_pad(size) - size)
        offset += _pad(size)
    head = b"GGUF" + struct.pack("<IQQ", 3, len(tensors), len(kv)) + body + table
    head += (b"\1" if dirty_padding else b"\0") * (_pad(len(head)) - len(head))
    if unpadded_end:
        data = data.rstrip(b"\0") if data.endswith(b"\0") else data
    return head + data + trailing
