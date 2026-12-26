"""Test PDFs built with pypdf's writer (no downloaded binaries), for P1.A3's extractor, sandbox and
step tests. Each page is a list of (text, font size) lines set in Helvetica, top to bottom.

    build_pdf(pages, outline=[(title, page_index, parent_title | None)], encrypt="pw" | "" | None,
              image_pages={i, ...}, title="metadata title")
"""

from __future__ import annotations

import io
import random
import zlib
from collections.abc import Collection, Sequence
from dataclasses import dataclass

from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    BooleanObject,
    ByteStringObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    StreamObject,
)

Line = tuple[str, float]

WORDS = (
    "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike november oscar papa"
).split()


def body_lines(n: int, count: int = 4, size: float = 10) -> list[Line]:
    """`count` body lines for page `n`, with words that differ from page to page (so they are never
    mistaken for a running header or footer)."""
    return [
        (f"{WORDS[(n * count + k) % 16]} paragraph explains the UART pin mux {WORDS[(n + k * 3) % 16]} {n}-{k}.", size)
        for k in range(count)
    ]


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def build_pdf(
    pages: Sequence[Sequence[Line]],
    *,
    outline: Sequence[tuple[str, int, str | None]] = (),
    encrypt: str | None = None,
    image_pages: Collection[int] = (),
    title: str | None = None,
) -> bytes:
    writer = PdfWriter()
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)
    for index, lines in enumerate(pages):
        page = writer.add_blank_page(612, 792)
        resources = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})})
        ops: list[str] = []
        y = 740.0
        for text, size in lines:
            ops.append(f"BT /F1 {size} Tf 72 {y} Td ({_escape(text)}) Tj ET")
            y -= size + 8
        if index in image_pages:
            image = StreamObject()
            image._data = b"\x00\x00\x00"
            image.update(
                {
                    NameObject("/Type"): NameObject("/XObject"),
                    NameObject("/Subtype"): NameObject("/Image"),
                    NameObject("/Width"): NumberObject(1),
                    NameObject("/Height"): NumberObject(1),
                    NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
                    NameObject("/BitsPerComponent"): NumberObject(8),
                }
            )
            resources[NameObject("/XObject")] = DictionaryObject({NameObject("/Im1"): writer._add_object(image)})
            ops.append("q 100 0 0 100 72 72 cm /Im1 Do Q")
        page[NameObject("/Resources")] = resources
        content = DecodedStreamObject()
        content.set_data("\n".join(ops).encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(content)
    parents: dict[str, object] = {}
    for entry_title, page_index, parent in outline:
        parents[entry_title] = writer.add_outline_item(title=entry_title, page_number=page_index, parent=parents.get(parent))
    if title is not None:
        writer.add_metadata({"/Title": title})
    if encrypt is not None:
        writer.encrypt(encrypt, owner_password="owner-secret", algorithm="AES-128")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def manual_pdf() -> bytes:
    """A 6-page manual: running header and footer on every page, an outline Intro (p1) > Setup (p3)
    > Pins (p4, under Setup), and an image-only last page."""
    pages: list[list[Line]] = []
    for i in range(5):
        pages.append([("SPRUIV7 AM62x Technical Reference Manual", 8), *body_lines(i), (f"Copyright 2026 Page {i + 1}", 8)])
    pages.append([("SPRUIV7 AM62x Technical Reference Manual", 8), (f"Copyright 2026 Page 6", 8)])
    return build_pdf(
        pages,
        outline=[("Intro", 0, None), ("Setup", 2, None), ("Pins", 3, "Setup")],
        image_pages={5},
        title="AM62x TRM",
    )


def flate_bomb_pdf(inflated_bytes: int = 500 * 1024 * 1024) -> bytes:
    """A one-page PDF whose content stream is FlateDecode data inflating to `inflated_bytes` zeros
    (500 MB by default, about 500 KB compressed)."""
    import zlib

    compressor = zlib.compressobj(9)
    chunk = b"\x00" * (1024 * 1024)
    parts = [compressor.compress(chunk) for _ in range(inflated_bytes // len(chunk))]
    parts.append(compressor.flush())
    data = b"".join(parts)
    writer = PdfWriter()
    page = writer.add_blank_page(612, 792)
    # A font resource, so text extraction really decodes the stream (pypdf skips a page without one).
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
    )
    stream = StreamObject()
    stream._data = data
    stream[NameObject("/Filter")] = NameObject("/FlateDecode")
    page[NameObject("/Contents")] = writer._add_object(stream)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def noise(size: int, seed: int = 0) -> bytes:
    """`size` bytes that do not compress away (an image that passes the blank filter)."""
    return random.Random(seed).randbytes(size)


def fake_jpeg(width: int, height: int, *, seed: int = 0, components: int = 3, size: int = 4096) -> bytes:
    """A JPEG as far as a header reader goes: JFIF, an EXIF segment, a comment, a baseline frame
    header and a scan of noise. No decoder is involved in the tests that use it."""

    def segment(marker: int, body: bytes) -> bytes:
        return bytes((0xFF, marker)) + (len(body) + 2).to_bytes(2, "big") + body

    frame = b"\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big") + bytes((components,))
    frame += b"".join(bytes((i + 1, 0x11, 0)) for i in range(components))
    scan = noise(size, seed).replace(b"\xff", b"\x00")
    return (
        b"\xff\xd8" + segment(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")
        + segment(0xE1, b"Exif\x00\x00GPS-SECRET") + segment(0xFE, b"made by somebody")
        + segment(0xC0, frame) + segment(0xDA, bytes((components,)) + b"\x01\x00" * components + b"\x00?\x00")
        + scan + b"\xff\xd9"
    )


@dataclass
class Picture:
    """An image XObject of a test PDF. `kind`: rgb, gray, indexed, bilevel, cmyk, jpeg, mask or
    ccitt. Pictures with the same fields are the same bytes; one object is shared by every page that
    names the same instance."""

    width: int = 200
    height: int = 160
    kind: str = "rgb"
    seed: int = 0
    alpha: bytes | None = None
    data: bytes | None = None  # raw samples (or the JPEG) instead of noise


def _flate(writer: PdfWriter, fields: dict, data: bytes) -> object:
    stream = StreamObject()
    stream._data = zlib.compress(data)
    stream.update({NameObject(k): v for k, v in fields.items()})
    stream[NameObject("/Filter")] = NameObject("/FlateDecode")
    return writer._add_object(stream)


def _picture(writer: PdfWriter, p: Picture) -> object:
    fields: dict = {
        "/Type": NameObject("/XObject"), "/Subtype": NameObject("/Image"),
        "/Width": NumberObject(p.width), "/Height": NumberObject(p.height), "/BitsPerComponent": NumberObject(8),
    }
    pixels = p.width * p.height
    if p.kind in ("jpeg", "ccitt"):
        stream = StreamObject()
        stream._data = p.data or fake_jpeg(p.width, p.height, seed=p.seed)
        stream.update({NameObject(k): v for k, v in fields.items()})
        stream[NameObject("/ColorSpace")] = NameObject("/DeviceRGB")
        stream[NameObject("/Filter")] = NameObject("/DCTDecode" if p.kind == "jpeg" else "/CCITTFaxDecode")
        return writer._add_object(stream)
    if p.kind == "rgb":
        fields["/ColorSpace"], data = NameObject("/DeviceRGB"), p.data or noise(pixels * 3, p.seed)
    elif p.kind == "cmyk":
        fields["/ColorSpace"], data = NameObject("/DeviceCMYK"), p.data or noise(pixels * 4, p.seed)
    elif p.kind in ("gray", "mask"):
        fields["/ColorSpace"], data = NameObject("/DeviceGray"), p.data or noise(pixels, p.seed)
        if p.kind == "mask":
            fields["/ImageMask"] = BooleanObject(True)
    elif p.kind == "bilevel":
        fields["/ColorSpace"], fields["/BitsPerComponent"] = NameObject("/DeviceGray"), NumberObject(1)
        data = p.data or noise((p.width + 7) // 8 * p.height, p.seed)
    else:  # indexed: four colours
        lookup = ByteStringObject(bytes((255, 0, 0, 0, 255, 0, 0, 0, 255, 9, 9, 9)))
        fields["/ColorSpace"] = ArrayObject(
            [NameObject("/Indexed"), NameObject("/DeviceRGB"), NumberObject(3), lookup]
        )
        data = p.data or bytes(b % 4 for b in noise(pixels, p.seed))
    if p.alpha is not None:
        fields["/SMask"] = _flate(
            writer,
            {
                "/Type": NameObject("/XObject"), "/Subtype": NameObject("/Image"),
                "/Width": NumberObject(p.width), "/Height": NumberObject(p.height),
                "/ColorSpace": NameObject("/DeviceGray"), "/BitsPerComponent": NumberObject(8),
            },
            p.alpha,
        )
    return _flate(writer, fields, data)


def pictures_pdf(pages: Sequence[tuple[Sequence[str], Sequence[Picture]]]) -> bytes:
    """Pages of (text lines, pictures). The i-th picture of a page is drawn 100 x 80 points at
    (72 + 120 * i, 100)."""
    writer = PdfWriter()
    font = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
    )
    shared: dict[int, object] = {}
    for lines, pictures in pages:
        page = writer.add_blank_page(612, 792)
        ops = [f"BT /F1 11 Tf 72 {740 - 20 * i} Td ({_escape(text)}) Tj ET" for i, text in enumerate(lines)]
        xobjects = DictionaryObject()
        for i, picture in enumerate(pictures):
            if id(picture) not in shared:
                shared[id(picture)] = _picture(writer, picture)
            xobjects[NameObject(f"/Im{i}")] = shared[id(picture)]
            ops.append(f"q 100 0 0 80 {72 + 120 * i} 100 cm /Im{i} Do Q")
        resources = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        if pictures:
            resources[NameObject("/XObject")] = xobjects
        page[NameObject("/Resources")] = resources
        content = DecodedStreamObject()
        content.set_data("\n".join(ops).encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(content)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()
