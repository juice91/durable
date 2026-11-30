"""Image bytes without an image library (docs/knowledge/images.md): a PNG writer and a JPEG header
reader, standard library only, so taking a PDF's raster images loads no native image decoder."""

from __future__ import annotations

import struct
import zlib

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# PNG colour types (those written here: no alpha).
GRAY, RGB, PALETTE = 0, 2, 3
_CHANNELS = {GRAY: 1, RGB: 3, PALETTE: 1}
# Start-of-frame markers (baseline to lossless); C4, C8 and CC are not frames.
_SOF = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}
# Application and comment segments dropped from a JPEG: EXIF (GPS), XMP, IPTC, comments. APP0 (JFIF),
# APP2 (the ICC profile) and APP14 (Adobe, which names the colour transform) stay.
_DROPPED = (frozenset(range(0xE1, 0xF0)) - {0xE2, 0xEE}) | {0xFE}


def row_bytes(width: int, color_type: int, bit_depth: int) -> int:
    return (width * _CHANNELS[color_type] * bit_depth + 7) // 8


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def encode_png(
    width: int, height: int, samples: bytes, *, color_type: int, bit_depth: int = 8,
    palette: bytes | None = None, stride: int | None = None, text: dict[str, str] | None = None,
) -> bytes:
    """A PNG of `samples`: rows top to bottom, each `stride` bytes (default: exactly the row's bytes;
    sub-byte depths are packed and every row starts on a byte, as in a PDF). ValueError when there
    are fewer bytes than the image needs."""
    need = row_bytes(width, color_type, bit_depth)
    step = need if stride is None else stride
    if width < 1 or height < 1 or step < need or len(samples) < step * (height - 1) + need:
        raise ValueError("not enough sample data for the image")
    view = memoryview(samples)
    compressor = zlib.compressobj(6)
    packed = [compressor.compress(b"\x00" + bytes(view[y * step : y * step + need])) for y in range(height)]
    packed.append(compressor.flush())
    out = [PNG_SIGNATURE, _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, bit_depth, color_type, 0, 0, 0))]
    if palette is not None:
        out.append(_chunk(b"PLTE", palette))
    for key, value in (text or {}).items():
        out.append(_chunk(b"tEXt", key.encode("latin-1") + b"\x00" + value.encode("latin-1")))
    out.append(_chunk(b"IDAT", b"".join(packed)))
    out.append(_chunk(b"IEND", b""))
    return b"".join(out)


def clean_jpeg(data: bytes) -> tuple[bytes, int, int, int] | None:
    """(the JPEG without its metadata segments, width, height, components), or None when `data` is
    not a JPEG whose frame header can be read."""
    if not data.startswith(b"\xff\xd8"):
        return None
    out = [b"\xff\xd8"]
    frame: tuple[int, int, int] | None = None
    i, n = 2, len(data)
    while i + 4 <= n:
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:  # fill byte
            i += 1
            continue
        if marker == 0xDA:  # start of scan: the rest is image data
            if frame is None:
                return None
            out.append(data[i:])
            return b"".join(out), *frame
        length = struct.unpack(">H", data[i + 2 : i + 4])[0]
        end = i + 2 + length
        if length < 2 or end > n:
            return None
        if marker in _SOF:
            if length < 8:
                return None
            height, width = struct.unpack(">HH", data[i + 5 : i + 9])
            if not width or not height:
                return None
            frame = (width, height, data[i + 9])
        if marker not in _DROPPED:
            out.append(data[i:end])
        i = end
    return None


__all__ = ["GRAY", "PALETTE", "PNG_SIGNATURE", "RGB", "clean_jpeg", "encode_png", "row_bytes"]
