"""The images of a PDF (docs/knowledge/images.md; worker side, run only in the sandbox child).

``extract_pdf_images(data, mode=..., limits=..., render=...)`` returns the images worth indexing:

- ``embedded``: the file's raster image XObjects (also inside form XObjects), written as they are
  (JPEG, metadata removed) or as PNG (Flate and friends; RGB, gray, ICC or indexed; a soft mask
  is flattened onto white). No image library is used. CCITT, JBIG2, JPEG 2000, CMYK and stencil masks are
  skipped.
- ``pages``: a page with no extractable text or with a figure caption is rendered by ``render`` (the
  sandbox passes a PDFium renderer only after restricting the process) and its raster images are not
  taken separately; every other page is read as ``embedded``.

Filters: at least MIN_SIDE pixels on each side, aspect at most MAX_ASPECT, at least MIN_STREAM_BYTES
of stored stream (and one per PIXELS_PER_STREAM_BYTE pixels), distinct by sha256 within the document, at most ``limits.max_images`` images,
``limits.max_total_bytes`` bytes and MAX_IMAGE_BYTES each. One unreadable image is counted and
skipped, never fatal."""

from __future__ import annotations

import hashlib
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from eap_schemas.knowledge import MAX_CAPTION_CHARS, MAX_IMAGE_BYTES

from eap_knowledge.errors import ExtractionFailed
from eap_knowledge.images import GRAY, PALETTE, RGB, clean_jpeg, encode_png, row_bytes

MIN_SIDE = 128
MAX_ASPECT = 8.0
MIN_STREAM_BYTES = 1024
# An image whose stored stream holds fewer than one byte per this many pixels is blank or a few rules.
PIXELS_PER_STREAM_BYTE = 512
MAX_PIXELS = 25_000_000
MAX_XOBJECTS_PER_PAGE = 256
MAX_FORM_DEPTH = 4
RENDER_DPI = 144
RENDER_MAX_SIDE = 2048
RENDER_MIN_SIDE = 64
IMAGE_ONLY_MAX_CHARS = 32  # as eap_knowledge.formats.pdf: a page with less has no text to speak of
MAX_CONTENT_OPERATIONS = 200_000
# "Figure 5-1. Title" / "Fig. 3. Title": the number is followed by a full stop, which a sentence that
# mentions a figure ("Figure 15 and Figure 16 show ...") does not have. Dot leaders mark a contents page.
CAPTION = re.compile(r"^\s*(?:Figure|Fig\.)\s*\d+(?:[-–.]\d+)*\.\s+\S")
_SAMPLE_FILTERS = frozenset({"/FlateDecode", "/LZWDecode", "/ASCII85Decode", "/ASCIIHexDecode", "/RunLengthDecode"})
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
_WS = re.compile(r"\s+")

# render(page_index, scale) -> (width, height, stride, channels, RGB samples)
Renderer = Callable[[int, float], tuple[int, int, int, int, bytes]]


@dataclass(frozen=True)
class ImageLimits:
    max_images: int = 64
    max_total_bytes: int = 20 * 1024 * 1024
    cpu_seconds: float | None = None  # stop rendering at 3/4 of the child's CPU limit, keeping what there is


@dataclass(frozen=True)
class PdfImage:
    data: bytes
    media_type: str
    width: int
    height: int
    page: int  # 1-based
    source: str  # "embedded" | "page"
    caption: str | None = None
    bbox: tuple[float, float, float, float] | None = None

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


@dataclass(frozen=True)
class PdfImages:
    images: tuple[PdfImage, ...]
    pages: int
    skipped: dict[str, int] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()


# --------------------------------------------------------------------------------------- captions


def _one_line(text: str) -> str:
    return _WS.sub(" ", _CONTROL.sub(" ", text)).strip()


def figure_captions(text: str) -> list[str]:
    """The page's figure caption lines, in order."""
    return [_one_line(line) for line in text.split("\n") if CAPTION.match(line) and ".." not in line]


def _page_caption(text: str, captions: list[str]) -> str | None:
    if captions:
        return "; ".join(captions)[:MAX_CAPTION_CHARS]
    # No figure line: the first line with words is the nearest thing to a heading.
    for line in text.split("\n"):
        candidate = _one_line(line)
        if sum(ch.isalpha() for ch in candidate) >= 3:
            return candidate[:MAX_CAPTION_CHARS]
    return None


# --------------------------------------------------------------------------------------- raster


class _Skip(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason


def _resolve(value: Any) -> Any:
    return value.get_object() if hasattr(value, "get_object") else value


def _filters(obj: Any) -> list[str]:
    value = _resolve(obj.get("/Filter"))
    if value is None:
        return []
    return [str(_resolve(v)) for v in value] if isinstance(value, list) else [str(value)]


def _components(space: Any) -> int | None:
    """1 or 3 for a gray or RGB colour space, else None."""
    space = _resolve(space)
    if isinstance(space, list) and space:
        family = str(_resolve(space[0]))
        if family == "/ICCBased" and len(space) > 1:
            n = int(_resolve(space[1]).get("/N", 0))
            return n if n in (1, 3) else None
        space = family
    return {"/DeviceGray": 1, "/CalGray": 1, "/DeviceRGB": 3, "/CalRGB": 3}.get(str(space))


def _palette(space: list[Any]) -> bytes:
    """An Indexed space's lookup table as RGB triples."""
    if len(space) < 4:
        raise _Skip("color_space")
    components = _components(space[1])
    high = int(_resolve(space[2]))
    lookup = _resolve(space[3])
    if hasattr(lookup, "get_data"):
        raw = lookup.get_data()
    else:
        raw = getattr(lookup, "original_bytes", lookup)
    if components is None or not 0 <= high <= 255 or not isinstance(raw, bytes):
        raise _Skip("color_space")
    raw = raw[: (high + 1) * components].ljust((high + 1) * components, b"\x00")
    if components == 1:
        raw = bytes(v for gray in raw for v in (gray, gray, gray))
    return raw


def _soft_mask(obj: Any, width: int, height: int) -> bytes | None:
    """The 8-bit gray soft mask of the same size, else None (the image is then opaque)."""
    mask = obj.get("/SMask")
    if mask is None:
        return None
    mask = _resolve(mask)
    if (int(mask.get("/Width", 0)), int(mask.get("/Height", 0)), int(mask.get("/BitsPerComponent", 0))) != (width, height, 8):
        return None
    if any(f not in _SAMPLE_FILTERS for f in _filters(mask)):
        return None
    data = mask.get_data()
    return data[: width * height] if len(data) >= width * height else None


def _on_white(samples: bytes, alpha: bytes, channels: int) -> bytes:
    """`samples` (interleaved, 8 bits) over white: a pixel less than half opaque becomes white. An
    embedding model and a viewer would otherwise see the colour under a transparent area (often
    black). Whole-buffer integer operations, so a page-sized image costs no per-pixel loop."""
    keep = alpha.translate(bytes(255 if a >= 128 else 0 for a in range(256)))
    if channels > 1:
        spread = bytearray(len(keep) * channels)
        for c in range(channels):
            spread[c::channels] = keep
        keep = bytes(spread)
    mask = int.from_bytes(keep, "big")
    white = ((1 << (8 * len(keep))) - 1) ^ mask
    return ((int.from_bytes(samples, "big") & mask) | white).to_bytes(len(keep), "big")


def _to_png(obj: Any, width: int, height: int) -> bytes:
    bits = int(obj.get("/BitsPerComponent", 0))
    space = _resolve(obj.get("/ColorSpace"))
    indexed = isinstance(space, list) and bool(space) and str(_resolve(space[0])) == "/Indexed"
    components = 1 if indexed else _components(space)
    if components is None or bits not in (1, 2, 4, 8) or (components == 3 and bits != 8):
        raise _Skip("color_space")
    decode = obj.get("/Decode")
    inverted = False
    if decode is not None:
        values = [float(_resolve(v)) for v in _resolve(decode)]
        default = [0.0, float((1 << bits) - 1)] if indexed else [0.0, 1.0] * components
        if values == [1.0, 0.0] and components == 1 and not indexed:
            inverted = True
        elif values != default:
            raise _Skip("color_space")
    color_type = PALETTE if indexed else (GRAY if components == 1 else RGB)
    need = row_bytes(width, color_type, bits) * height
    samples = obj.get_data()
    if len(samples) < need:
        raise _Skip("unreadable")
    samples = samples[:need]
    if inverted:
        samples = samples.translate(bytes(255 - v for v in range(256)))
    palette = _palette(space) if indexed else None
    alpha = _soft_mask(obj, width, height) if bits == 8 else None
    if alpha is not None:
        if palette is not None:  # PNG has no palette with a separate alpha plane: expand to RGBA
            expanded = bytearray(len(samples) * 3)
            full = palette.ljust(768, b"\x00")
            for channel in range(3):
                expanded[channel::3] = samples.translate(full[channel::3])
            samples, components, palette, color_type = bytes(expanded), 3, None, RGB
        samples = _on_white(samples, alpha, components)
    return encode_png(width, height, samples, color_type=color_type, bit_depth=bits, palette=palette)


def _raster(obj: Any) -> tuple[bytes, str, int, int]:
    """(bytes, media type, width, height) of an image XObject; _Skip with a reason otherwise."""
    width, height = int(obj.get("/Width", 0)), int(obj.get("/Height", 0))
    if min(width, height) < MIN_SIDE:
        raise _Skip("small")
    if max(width, height) > MAX_ASPECT * min(width, height):
        raise _Skip("aspect")
    if width * height > MAX_PIXELS:
        raise _Skip("too_large")
    if bool(_resolve(obj.get("/ImageMask", False))):
        raise _Skip("mask")
    if len(getattr(obj, "_data", b"")) < max(MIN_STREAM_BYTES, width * height // PIXELS_PER_STREAM_BYTE):
        raise _Skip("blank")
    filters = _filters(obj)
    if filters and filters[-1] == "/DCTDecode" and all(f in _SAMPLE_FILTERS for f in filters[:-1]):
        cleaned = clean_jpeg(obj.get_data())
        if cleaned is None:
            raise _Skip("unreadable")
        data, width, height, components = cleaned  # the frame header is what a decoder will see
        if components not in (1, 3):
            raise _Skip("color_space")
        if min(width, height) < MIN_SIDE or width * height > MAX_PIXELS:
            raise _Skip("small" if min(width, height) < MIN_SIDE else "too_large")
        return data, "image/jpeg", width, height
    if any(f not in _SAMPLE_FILTERS for f in filters):
        raise _Skip("encoding")
    return _to_png(obj, width, height), "image/png", width, height


def _image_objects(resources: Any, seen: set[int], depth: int = 0) -> Any:
    """(resource name or None when nested, object id, image XObject) of a resource dictionary."""
    resources = _resolve(resources)
    xobjects = _resolve(resources.get("/XObject")) if resources is not None else None
    if xobjects is None:
        return
    for name, reference in list(xobjects.items())[:MAX_XOBJECTS_PER_PAGE]:
        obj = _resolve(reference)
        ident = getattr(reference, "idnum", None) or id(obj)
        subtype = obj.get("/Subtype")
        if subtype == "/Image":
            yield (str(name) if depth == 0 else None), ident, obj
        elif subtype == "/Form" and depth < MAX_FORM_DEPTH and ident not in seen:
            seen.add(ident)
            yield from _image_objects(obj.get("/Resources"), seen, depth + 1)


def _multiply(a: tuple[float, ...], b: tuple[float, ...]) -> tuple[float, ...]:
    return (
        a[0] * b[0] + a[1] * b[2], a[0] * b[1] + a[1] * b[3], a[2] * b[0] + a[3] * b[2], a[2] * b[1] + a[3] * b[3],
        a[4] * b[0] + a[5] * b[2] + b[4], a[4] * b[1] + a[5] * b[3] + b[5],
    )


def _placements(reader: Any, page: Any) -> dict[str, tuple[float, float, float, float]]:
    """Where the page's own content stream draws each of its XObjects (the first time), in points.
    Images drawn inside a form XObject have no entry."""
    from pypdf.generic import ContentStream

    out: dict[str, tuple[float, float, float, float]] = {}
    try:
        contents = page.get_contents()
        if contents is None:
            return out
        matrix: tuple[float, ...] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        stack: list[tuple[float, ...]] = []
        for operands, operator in ContentStream(contents, reader).operations[:MAX_CONTENT_OPERATIONS]:
            if operator == b"q":
                stack.append(matrix)
            elif operator == b"Q" and stack:
                matrix = stack.pop()
            elif operator == b"cm" and len(operands) == 6:
                matrix = _multiply(tuple(float(v) for v in operands), matrix)
            elif operator == b"Do" and operands and str(operands[0]) not in out:
                a, b, c, d, e, f = matrix
                xs = (e, a + e, c + e, a + c + e)
                ys = (f, b + f, d + f, b + d + f)
                out[str(operands[0])] = tuple(round(v, 2) for v in (min(xs), min(ys), max(xs), max(ys)))
    except Exception:  # noqa: BLE001 - a position is optional
        return out
    return out


# --------------------------------------------------------------------------------------- rendering


def _rendered(render: Renderer, index: int, page: Any) -> tuple[bytes, int, int] | None:
    """The page as PNG at RENDER_DPI (at most RENDER_MAX_SIDE), smaller if it is over the byte cap."""
    box = page.mediabox
    longest = max(abs(float(box.width)), abs(float(box.height)), 1.0)
    scale = min(RENDER_DPI / 72, RENDER_MAX_SIDE / longest)
    for _ in range(3):
        width, height, stride, channels, samples = render(index, scale)
        if min(width, height) < RENDER_MIN_SIDE or channels not in (1, 3):
            return None
        data = encode_png(width, height, samples, color_type=GRAY if channels == 1 else RGB, stride=stride)
        if len(data) <= MAX_IMAGE_BYTES:
            return data, width, height
        scale *= 0.7
    return None


# --------------------------------------------------------------------------------------- entry


class _Collector:
    def __init__(self, limits: ImageLimits) -> None:
        self.limits = limits
        self.images: list[PdfImage] = []
        self.seen: set[str] = set()
        self.total = 0
        self.skipped: Counter[str] = Counter()

    @property
    def full(self) -> bool:
        return len(self.images) >= self.limits.max_images

    def add(self, image: PdfImage) -> None:
        if len(image.data) > MAX_IMAGE_BYTES:
            self.skipped["too_large"] += 1
        elif image.sha256 in self.seen:
            self.skipped["duplicate"] += 1
        elif self.full or self.total + len(image.data) > self.limits.max_total_bytes:
            self.skipped["over_limit"] += 1
        else:
            self.seen.add(image.sha256)
            self.total += len(image.data)
            self.images.append(image)


def extract_pdf_images(
    data: bytes, *, mode: str, limits: ImageLimits | None = None, render: Renderer | None = None,
    max_pages: int = 2_000,
) -> PdfImages:
    """The images of a PDF in ``mode`` (``embedded`` or ``pages``). ``render`` None in ``pages`` mode
    (no isolation, no PDFium) warns ``render_unavailable`` and reads every page as ``embedded``.
    Raises ExtractionFailed for a file that cannot be read at all."""
    from pypdf import apply_configuration

    from eap_knowledge.formats.pdf import _open

    if mode not in ("embedded", "pages"):
        raise ExtractionFailed("extract_failed", "unknown image mode")
    limits = limits or ImageLimits()
    found = _Collector(limits)
    warnings: list[str] = []
    if mode == "pages" and render is None:
        warnings.append("render_unavailable")
    try:
        with apply_configuration(jbig2dec_binary=None):
            reader = _open(data)
            count = len(reader.pages)
            if count > max_pages:
                raise ExtractionFailed("extract_limit", f"the PDF has more than {max_pages} pages")
            tried: set[int] = set()
            for index in range(count):
                if found.full:
                    warnings.append("image_limit_reached")
                    break
                _page_images(reader, index, mode, render, found, warnings, tried)
    except ExtractionFailed:
        raise
    except MemoryError:
        raise ExtractionFailed("extract_memory") from None
    except Exception as exc:  # noqa: BLE001 - a pypdf failure is this document's failure (type only)
        raise ExtractionFailed("extract_failed", f"pypdf: {type(exc).__name__}") from None
    return PdfImages(tuple(found.images), count, dict(found.skipped), tuple(dict.fromkeys(warnings)))


def _page_images(
    reader: Any, index: int, mode: str, render: Renderer | None, found: _Collector, warnings: list[str], tried: set[int]
) -> None:
    from eap_knowledge.formats.pdf import _clean

    try:
        page = reader.pages[index]
        objects = list(_image_objects(page.get("/Resources"), set()))
    except Exception:  # noqa: BLE001 - a broken page has no images
        found.skipped["unreadable_page"] += 1
        return
    rendering = mode == "pages" and render is not None
    if not rendering and all(ident in tried for _, ident, _ in objects):
        return  # nothing to take: do not extract the page's text
    try:
        text = _clean(page.extract_text(extraction_mode="plain") or "")
    except Exception:  # noqa: BLE001 - a page without readable text still has its images
        text = ""
    captions = figure_captions(text)
    if rendering and (captions or len("".join(text.split())) < IMAGE_ONLY_MAX_CHARS):
        if found.limits.cpu_seconds is not None and time.process_time() > 0.75 * found.limits.cpu_seconds:
            warnings.append("render_cpu_budget")
        else:
            try:
                rendered = _rendered(render, index, page)
            except MemoryError:
                raise
            except Exception:  # noqa: BLE001 - this page only
                rendered = None
            if rendered is not None:
                png, width, height = rendered
                found.add(PdfImage(png, "image/png", width, height, index + 1, "page", _page_caption(text, captions)))
                return
            found.skipped["render_failed"] += 1
    placements: dict[str, tuple[float, float, float, float]] | None = None
    position = 0
    for name, ident, obj in objects:
        if ident in tried:  # the same object on an earlier page: a running logo
            continue
        tried.add(ident)
        try:
            raw, media_type, width, height = _raster(obj)
        except _Skip as exc:
            found.skipped[exc.reason] += 1
            continue
        except MemoryError:
            raise
        except Exception:  # noqa: BLE001 - one broken image
            found.skipped["unreadable"] += 1
            continue
        if placements is None:
            placements = _placements(reader, page)
        # As many captions as images: they pair up in order. Otherwise every image gets the page's.
        paired = captions[position] if len(captions) == len(objects) else None
        position += 1
        found.add(PdfImage(
            raw, media_type, width, height, index + 1, "embedded",
            (paired or _page_caption(text, captions) or "")[:MAX_CAPTION_CHARS] or None,
            placements.get(name) if name is not None else None,
        ))


__all__ = [
    "CAPTION",
    "ImageLimits",
    "PdfImage",
    "PdfImages",
    "Renderer",
    "extract_pdf_images",
    "figure_captions",
]
