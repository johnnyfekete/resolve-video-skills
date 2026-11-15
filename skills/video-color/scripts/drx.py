"""Read, patch and write DaVinci Resolve grade files (.drx).

A .drx is XML. The node graph of the clip grade is the first `<Body>` element: hex text of one
flag byte (0x81) followed by a zstd frame that holds a protobuf message (no schema is
published; the field numbers below were read from files Resolve 21 exported, see
references/resolve-notes.md):

    body.1            the graph
      .7 (repeated)   one node: .6 label, .9 corrections, .10 tool data (an OFX plugin's parameters)
        .9.1.6.2.3 (repeated)   one correction value: .1 parameter id, .2 {.1 float | .2 int | .5 string}
        .10.1 (repeated).2.21   an OFX plugin: .2 plugin id, .5 (repeated) {.1 name, .2 {.3 int | .5 string}}

The scripting API cannot add nodes or set OFX parameters, so this module does it in the file:
decode, change values, encode. Writing needs no zstd library (a zstd frame may store its data
uncompressed); reading a file Resolve wrote needs one (Python 3.14's `compression.zstd`, the
`zstandard` package or the `zstd` command), reading a file this module wrote needs none.
"""
from __future__ import annotations

import re
import shutil
import struct
import subprocess

FLAG = 0x81
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
BLOCK_MAX = 1 << 17
CST_PLUGIN = "com.blackmagicdesign.resolvefx.colorspacetransformv2"

# correction parameter ids (.9.1.6.2.3.1), read from exported grades
LIFT = (100663320, 100663321, 100663322, 100663323)      # Y, R, G, B
GAIN = (100663325, 100663326, 100663327, 100663328)
GAMMA = (100663330, 100663331, 100663332, 100663333)
OFFSET = (100663421, 100663422, 100663423)                # R, G, B
PIVOT, CONTRAST, SATURATION = 2248147136, 2248147137, 2248148482
LUT_KIND, LUT_PATH = 2248147104, 2248147105

_BODY = re.compile(r"<Body>([0-9a-fA-F]*)</Body>")


class DrxError(ValueError):
    pass


# ---------------------------------------------------------------- zstd (stored frames)

def zstd_store(data: bytes) -> bytes:
    """A valid zstd frame that stores `data` uncompressed (raw blocks)."""
    out = bytearray(ZSTD_MAGIC + b"\xa0" + struct.pack("<I", len(data)))   # single segment, 4-byte size
    chunks = [data[i:i + BLOCK_MAX] for i in range(0, len(data), BLOCK_MAX)] or [b""]
    for n, chunk in enumerate(chunks):
        header = (len(chunk) << 3) | (n == len(chunks) - 1)
        out += struct.pack("<I", header)[:3] + chunk
    return bytes(out)


def _stored(frame: bytes) -> bytes | None:
    """The content of a frame made only of raw and RLE blocks; None when it is compressed."""
    if frame[:4] != ZSTD_MAGIC:
        raise DrxError("not a zstd frame")
    desc = frame[4]
    single, dict_bytes = desc >> 5 & 1, (0, 1, 2, 4)[desc & 3]
    fcs_bytes = (1 if single else 0, 2, 4, 8)[desc >> 6]
    pos = 5 + (0 if single else 1) + dict_bytes + fcs_bytes
    out = bytearray()
    while True:
        header = int.from_bytes(frame[pos:pos + 3], "little")
        pos += 3
        last, kind, size = header & 1, header >> 1 & 3, header >> 3
        if kind == 0:
            out += frame[pos:pos + size]
            pos += size
        elif kind == 1:
            out += frame[pos:pos + 1] * size
            pos += 1
        else:
            return None
        if last:
            return bytes(out)


def zstd_decompress(frame: bytes) -> bytes:
    data = _stored(frame)
    if data is not None:
        return data
    try:
        from compression import zstd   # Python 3.14+
        return zstd.decompress(frame)
    except ImportError:
        pass
    try:
        import zstandard
        return zstandard.ZstdDecompressor().decompressobj().decompress(frame)
    except ImportError:
        pass
    if shutil.which("zstd"):
        return subprocess.run(["zstd", "-d", "-c"], input=frame, capture_output=True, check=True).stdout
    raise DrxError("reading a grade file exported by Resolve needs zstd: Python 3.14 or newer, "
                   "`pip install zstandard`, or the `zstd` command")


# ---------------------------------------------------------------- protobuf (no schema)

Field = tuple[int, int, object]   # (field number, wire type, value); bytes except for varints


def _varint(b: bytes, i: int) -> tuple[int, int]:
    v = shift = 0
    while True:
        if i >= len(b):
            raise DrxError("truncated varint")
        c = b[i]
        i += 1
        v |= (c & 0x7F) << shift
        shift += 7
        if not c & 0x80:
            return v, i


def _enc_varint(v: int) -> bytes:
    out = bytearray()
    while True:
        c = v & 0x7F
        v >>= 7
        out.append(c | (0x80 if v else 0))
        if not v:
            return bytes(out)


def fields(b: bytes) -> list[Field]:
    """One level of a protobuf message. Nested messages stay bytes; call fields() on them."""
    out, i = [], 0
    while i < len(b):
        key, i = _varint(b, i)
        num, wire = key >> 3, key & 7
        if wire == 0:
            v, i = _varint(b, i)
        elif wire in (1, 5):
            n = 8 if wire == 1 else 4
            v, i = b[i:i + n], i + n
        elif wire == 2:
            n, i = _varint(b, i)
            v, i = b[i:i + n], i + n
        else:
            raise DrxError(f"unsupported wire type {wire}")
        if i > len(b) or num == 0:
            raise DrxError("not a protobuf message")
        out.append((num, wire, v))
    return out


def encode(fs: list[Field]) -> bytes:
    out = bytearray()
    for num, wire, v in fs:
        out += _enc_varint(num << 3 | wire)
        if wire == 0:
            out += _enc_varint(v)
        elif wire == 2:
            out += _enc_varint(len(v)) + v
        else:
            out += v
    return bytes(out)


def _first(fs: list[Field], num: int):
    return next((v for n, _, v in fs if n == num), None)


def _edit(b: bytes, path: tuple[int, ...], fn) -> bytes:
    """Rewrite every message found at `path` (field numbers, repeated fields included) with
    fn(list of fields) -> list of fields. Enclosing lengths are recomputed by encode()."""
    fs = fields(b)
    if not path:
        return encode(fn(fs))
    return encode([(n, w, _edit(v, path[1:], fn) if n == path[0] and w == 2 else v) for n, w, v in fs])


def _value(v) -> Field:
    if isinstance(v, bool) or isinstance(v, int):
        return (3, 0, int(v))
    if isinstance(v, float):
        return (1, 5, struct.pack("<f", v))
    return (5, 2, str(v).encode())


# ---------------------------------------------------------------- the graph

def nodes(body: bytes) -> list[dict]:
    """Per node, in file order: label, correction values by parameter id, OFX plugin and its
    parameters. (File order is not always the order of the node chain.)"""
    out = []
    for n, w, node in fields(_first(fields(body), 1) or b""):
        if n != 7 or w != 2:
            continue
        nf = fields(node)
        info = {"label": (_first(nf, 6) or b"").decode(), "index": _first(nf, 2), "values": {},
                "plugin": None, "ofx": {}}
        for group in (v for n9, w9, c in nf if n9 == 9 and w9 == 2
                      for n1, _, v in fields(c) if n1 == 1):
            for n6, _, v6 in fields(group):
                if n6 != 6:
                    continue
                for n2, _, v2 in fields(v6):
                    if n2 != 2:
                        continue
                    for n3, _, v3 in fields(v2):
                        if n3 == 3:
                            entry = fields(v3)
                            info["values"][_first(entry, 1)] = _decode(fields(_first(entry, 2) or b""))
        for tool in (v for n10, w10, c in nf if n10 == 10 and w10 == 2
                     for n1, _, v in fields(c) if n1 == 1):
            plugin = _first(fields(_first(fields(tool), 2) or b""), 21)
            if plugin is None:
                continue
            pf = fields(plugin)
            info["plugin"] = (_first(pf, 2) or b"").decode()
            for n5, _, v5 in pf:
                if n5 == 5:
                    entry = fields(v5)
                    info["ofx"][(_first(entry, 1) or b"").decode()] = _decode(fields(_first(entry, 2) or b""))
        out.append(info)
    return out


def _decode(value_fields: list[Field]):
    if not value_fields:
        return None
    n, w, v = value_fields[0]
    if w == 5:
        return round(struct.unpack("<f", v)[0], 6)
    if w == 1:
        return struct.unpack("<d", v)[0]
    if w == 2:
        try:
            return v.decode()
        except UnicodeDecodeError:
            return v
    return v


def _on_node(body: bytes, label: str, fn) -> bytes:
    hit = []

    def node(nf):
        if (_first(nf, 6) or b"").decode() != label:
            return nf
        hit.append(1)
        return fn(nf)
    out = _edit(body, (1, 7), node)
    if not hit:
        raise DrxError(f"no node labelled {label!r} in the grade")
    return out


def set_ofx(body: bytes, label: str, params: dict) -> bytes:
    """Set OFX parameters (name -> str or int) of the plugin on the node labelled `label`.
    Every name must already exist in the file."""
    missing = set(params)

    def plugin(pf):
        out = []
        for n, w, v in pf:
            if n == 5 and w == 2:
                entry = fields(v)
                name = (_first(entry, 1) or b"").decode()
                if name in params:
                    missing.discard(name)
                    v = encode([(1, 2, name.encode()), (2, 2, encode([_value(params[name])]))])
            out.append((n, w, v))
        return out

    def node(nf):
        return [(n, w, _edit(v, (1, 2, 21), plugin) if n == 10 and w == 2 else v) for n, w, v in nf]
    out = _on_node(body, label, node)
    if missing:
        raise DrxError(f"node {label!r} has no OFX parameter {', '.join(sorted(missing))}")
    return out


def set_values(body: bytes, label: str, values: dict) -> bytes:
    """Set correction values (parameter id -> float, int or str; None removes it) on the node
    labelled `label`. The node must already carry at least one correction value."""
    done = []

    def group(gf):
        done.append(1)
        out, left = [], dict(values)
        for n, w, v in gf:
            if n == 3 and w == 2:
                pid = _first(fields(v), 1)
                if pid in left:
                    new = left.pop(pid)
                    if new is None:
                        continue
                    v = encode([(1, 0, pid), (2, 2, encode([_value_typed(new)]))])
            out.append((n, w, v))
        for pid, new in left.items():
            if new is not None:
                out.append((3, 2, encode([(1, 0, pid), (2, 2, encode([_value_typed(new)]))])))
        return out

    def node(nf):
        return [(n, w, _edit(v, (1, 6, 2), group) if n == 9 and w == 2 else v) for n, w, v in nf]
    out = _on_node(body, label, node)
    if not done:
        raise DrxError(f"node {label!r} carries no correction values to change")
    return out


def _value_typed(v) -> Field:
    """Correction values: floats in .1, ints in .2, strings in .5."""
    if isinstance(v, float):
        return (1, 5, struct.pack("<f", v))
    if isinstance(v, int):
        return (2, 0, v)
    return (5, 2, v if isinstance(v, bytes) else str(v).encode())


# ---------------------------------------------------------------- the file

def read_body(text: str) -> bytes:
    """The decoded clip-grade message (the first <Body>) of a .drx file's text."""
    m = _BODY.search(text)
    if not m:
        raise DrxError("no <Body> in the grade file")
    raw = bytes.fromhex(m.group(1))
    if not raw or raw[0] != FLAG:
        raise DrxError("unknown <Body> encoding")
    return zstd_decompress(raw[1:])


def write_body(text: str, body: bytes) -> str:
    """The .drx text with its clip-grade message replaced."""
    hexed = (bytes([FLAG]) + zstd_store(body)).hex()
    out, n = _BODY.subn(lambda _: f"<Body>{hexed}</Body>", text, count=1)
    if not n:
        raise DrxError("no <Body> in the grade file")
    return out


def scrub(text: str) -> str:
    """Remove what identifies the project a grade was exported from: the timeline name, the
    gallery path and the thumbnails (pictures of the footage)."""
    text = re.sub(r"<SrcHint>[^<]*</SrcHint>", "<SrcHint>template</SrcHint>", text)
    text = re.sub(r"<GalleryPath>[^<]*</GalleryPath>", "<GalleryPath/>", text)
    text = re.sub(r"<Buffer>[^<]*</Buffer>", "<Buffer/>", text)
    text = re.sub(r"<ClipThumbnails>[^<]*</ClipThumbnails>", "<ClipThumbnails/>", text)
    return text
