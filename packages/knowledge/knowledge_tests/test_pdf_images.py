"""The images of a PDF (eap_knowledge.formats.pdf_images), docs/knowledge/images.md."""

from __future__ import annotations

import hashlib
import struct
import zlib

import pytest

from eap_knowledge import ExtractionFailed
from eap_knowledge.formats.pdf_images import ImageLimits, extract_pdf_images, figure_captions
from eap_knowledge.images import clean_jpeg, encode_png
from eap_knowledge.isolation import IsolationUnavailable, seccomp_program
from eap_schemas.knowledge import MAX_IMAGE_BYTES

from knowledge_tests.pdf_fixtures import Picture, fake_jpeg, noise, pictures_pdf

TEXT = ["Pin configuration of the device and its signals.", "Figure 4-1. DBV Package, 5-Pin SOT-23"]


def png_rows(data: bytes) -> tuple[int, int, int, int, bytes]:
    """(width, height, bit depth, colour type, the rows without their filter bytes) of our PNG."""
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    offset, idat, header = 8, b"", None
    while offset < len(data):
        length = struct.unpack(">I", data[offset : offset + 4])[0]
        kind, body = data[offset + 4 : offset + 8], data[offset + 8 : offset + 8 + length]
        assert struct.unpack(">I", data[offset + 8 + length : offset + 12 + length])[0] == zlib.crc32(kind + body)
        if kind == b"IHDR":
            header = struct.unpack(">IIBB", body[:10])
        elif kind == b"IDAT":
            idat += body
        offset += 12 + length
    width, height, depth, color = header
    raw = zlib.decompress(idat)
    stride = len(raw) // height
    assert all(raw[y * stride] == 0 for y in range(height))
    return width, height, depth, color, b"".join(raw[y * stride + 1 : (y + 1) * stride] for y in range(height))


def test_png_writer_keeps_the_samples_and_drops_row_padding():
    padded = b"\x01\x02\x03\xee\x04\x05\x06\xee"  # 1 x 2 RGB, stride 4
    assert png_rows(encode_png(1, 2, padded, color_type=2, stride=4))[4] == b"\x01\x02\x03\x04\x05\x06"
    with pytest.raises(ValueError):
        encode_png(4, 4, b"\x00" * 5, color_type=2)


def test_jpeg_metadata_is_removed_and_the_size_comes_from_the_frame():
    data, width, height, components = clean_jpeg(fake_jpeg(321, 200))
    assert (width, height, components) == (321, 200, 3)
    assert b"GPS-SECRET" not in data and b"made by somebody" not in data and b"JFIF" in data
    assert data.endswith(b"\xff\xd9")
    assert clean_jpeg(b"\x89PNG....") is None
    assert clean_jpeg(b"\xff\xd8\xff\xe0\xff\xff") is None  # a segment longer than the file


@pytest.mark.parametrize("kind,color,depth", [("rgb", 2, 8), ("gray", 0, 8), ("indexed", 3, 8), ("bilevel", 0, 1)])
def test_a_flate_raster_becomes_a_png_of_the_same_samples(kind, color, depth):
    out = extract_pdf_images(pictures_pdf([(TEXT, [Picture(1024, 300, kind=kind)])]), mode="embedded")
    (image,) = out.images
    assert (image.media_type, image.width, image.height, image.page, image.source) == (
        "image/png", 1024, 300, 1, "embedded")
    assert png_rows(image.data)[:4] == (1024, 300, depth, color)
    assert image.caption == "Figure 4-1. DBV Package, 5-Pin SOT-23"
    assert image.bbox == (72.0, 100.0, 172.0, 180.0)
    assert image.sha256 == hashlib.sha256(image.data).hexdigest()


def test_a_soft_mask_is_flattened_onto_white():
    pixels = 160 * 160
    alpha = bytes((255, 0)) * (pixels // 2)
    samples = noise(pixels * 3, 5)
    out = extract_pdf_images(
        pictures_pdf([(TEXT, [Picture(160, 160, data=samples, alpha=alpha)])]), mode="embedded"
    )
    rows = png_rows(out.images[0].data)[4]
    assert rows[0:3] == samples[0:3]  # opaque: kept
    assert rows[3:6] == b"\xff\xff\xff"  # transparent: white, not the colour underneath


def test_a_jpeg_stream_is_kept_without_its_metadata():
    out = extract_pdf_images(pictures_pdf([(TEXT, [Picture(400, 300, kind="jpeg")])]), mode="embedded")
    (image,) = out.images
    assert (image.media_type, image.width, image.height) == ("image/jpeg", 400, 300)
    assert b"GPS-SECRET" not in image.data


@pytest.mark.parametrize(
    "picture,reason",
    [
        (Picture(127, 400), "small"),
        (Picture(1300, 150), "aspect"),
        (Picture(300, 300, kind="mask"), "mask"),
        (Picture(300, 300, kind="cmyk"), "color_space"),
        (Picture(300, 300, kind="ccitt", data=b"\x00" * 4000), "encoding"),
        (Picture(300, 300, data=b"\x00" * 270_000), "blank"),
    ],
)
def test_decorative_and_unsupported_images_are_counted_and_skipped(picture, reason):
    out = extract_pdf_images(pictures_pdf([(TEXT, [picture])]), mode="embedded")
    assert out.images == () and out.skipped == {reason: 1}


def test_one_picture_is_taken_once_per_document():
    logo, copy = Picture(seed=1), Picture(seed=1)  # one shared object, and an identical second object
    out = extract_pdf_images(pictures_pdf([(TEXT, [logo]), (TEXT, [logo]), (TEXT, [copy])]), mode="embedded")
    assert [i.page for i in out.images] == [1]
    assert out.skipped == {"duplicate": 1}  # the shared object is not even read again


def test_captions_pair_with_images_when_their_numbers_agree():
    lines = ["Figure 1. First diagram", "Figure 2. Second diagram"]
    out = extract_pdf_images(pictures_pdf([(lines, [Picture(seed=1), Picture(seed=2)])]), mode="embedded")
    assert [i.caption for i in out.images] == lines
    alone = extract_pdf_images(pictures_pdf([(["Layout Guidelines"], [Picture(seed=3)])]), mode="embedded")
    assert alone.images[0].caption == "Layout Guidelines"


def test_caption_lines_are_captions_not_sentences_or_contents_entries():
    text = "\n".join([
        "Figure 5-1. I2C Interface Timing",
        "Figure 15 and Figure 16 show write operations.",
        "Figure 7-1. Block Diagram ........ 12",
        "Fig. 3. Offset vs Temperature",
        "See Figure 2. for details",
    ])
    assert figure_captions(text) == ["Figure 5-1. I2C Interface Timing", "Fig. 3. Offset vs Temperature"]


def test_the_per_document_caps_hold():
    pages = [(TEXT, [Picture(seed=n)]) for n in range(5)]
    out = extract_pdf_images(pictures_pdf(pages), mode="embedded", limits=ImageLimits(max_images=2))
    assert len(out.images) == 2 and "image_limit_reached" in out.warnings
    size = len(out.images[0].data)
    out = extract_pdf_images(pictures_pdf(pages), mode="embedded", limits=ImageLimits(max_total_bytes=size + 10))
    assert len(out.images) == 1 and out.skipped["over_limit"] == 4


def test_an_image_over_the_byte_cap_is_skipped():
    out = extract_pdf_images(pictures_pdf([(TEXT, [Picture(900, 900)])]), mode="embedded")
    assert out.images == () and out.skipped == {"too_large": 1} and 900 * 900 * 3 > MAX_IMAGE_BYTES


def _fake_render(calls: list):
    def render(index: int, scale: float):
        calls.append((index, round(scale, 3)))
        width, height = int(612 * scale), int(792 * scale)
        return width, height, width * 3, 3, bytes((index,)) * (width * height * 3)

    return render


def test_pages_mode_renders_captioned_and_textless_pages_and_reads_the_others():
    pages = [
        (TEXT, [Picture(seed=1)]),  # captioned: rendered, its raster is not taken separately
        (["Plain prose about power supply recommendations and more."], [Picture(seed=2)]),
        ([], [Picture(seed=3)]),  # no text: rendered
        (["Plain prose about power supply recommendations, second page."], []),
    ]
    calls: list = []
    out = extract_pdf_images(pictures_pdf(pages), mode="pages", render=_fake_render(calls))
    assert [(i.page, i.source) for i in out.images] == [(1, "page"), (2, "embedded"), (3, "page")]
    assert calls == [(0, 2.0), (2, 2.0)]  # 144 dpi
    assert out.images[0].caption == "Figure 4-1. DBV Package, 5-Pin SOT-23"
    assert (out.images[0].width, out.images[0].height, out.images[0].media_type) == (1224, 1584, "image/png")
    assert out.warnings == ()


def test_pages_mode_without_a_renderer_falls_back_to_the_rasters():
    out = extract_pdf_images(pictures_pdf([(TEXT, [Picture(seed=1)])]), mode="pages", render=None)
    assert [i.source for i in out.images] == ["embedded"] and out.warnings == ("render_unavailable",)


def test_a_page_that_fails_to_render_keeps_its_rasters():
    def broken(index: int, scale: float):
        raise RuntimeError("pdfium says no")

    out = extract_pdf_images(pictures_pdf([(TEXT, [Picture(seed=1)])]), mode="pages", render=broken)
    assert [i.source for i in out.images] == ["embedded"] and out.skipped == {"render_failed": 1}


def test_a_file_that_is_no_pdf_fails():
    with pytest.raises(ExtractionFailed):
        extract_pdf_images(b"%PDF-1.7 nonsense", mode="embedded")
    with pytest.raises(ExtractionFailed):
        extract_pdf_images(b"%PDF-", mode="off")


def test_seccomp_program_covers_both_architectures_and_refuses_others():
    for machine in ("x86_64", "aarch64"):
        program = seccomp_program(machine)
        assert program[-1] == (0x06, 0, 0, 0x7FFF0000) and len(program) < 4096
        # Every jump lands inside the program.
        assert all(i + 1 + max(jt, jf) < len(program) for i, (_, jt, jf, _) in enumerate(program[:-1]))
    with pytest.raises(IsolationUnavailable):
        seccomp_program("riscv64")
