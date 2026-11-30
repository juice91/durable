# Images in knowledge bases

A knowledge base can index the figures of its PDFs next to their text, so a text query finds a pin-out, a block diagram
or a plot. First user: a catalogue of semiconductor datasheets. Off by default; nothing is re-ingested or
re-embedded until an operator turns it on.

This replaces the image part of the RAG P1 plan (part 2). It keeps the plan's `ExtractConfig.pdf_images` switch and its
isolation gate for native decoders, and drops Pillow, image documents, thumbnails and the asset table.

## What the sample says

Eight public datasheets of one catalogue (429 pages) were measured with `pypdf` before choosing a default:

- 0 to 3 pages per document have no extractable text. Rendering only those pages finds almost nothing.
- Few figures are raster images: 1 to 17 per document are at least 128 x 128 pixels, and several of those are 1-bit
  decorations repeated in every datasheet.
- Block diagrams, pin-outs, timing diagrams and plots are vector graphics on pages with a `Figure N.` caption
  (about 7 to 27 pages per document).

So a useful setting for datasheets renders captioned pages as well.

## Modes (`chunking.extract.pdf_images`)

| Mode | Images taken from a PDF |
|---|---|
| unset / `off` | none (every existing knowledge base) |
| `embedded` | its raster image XObjects |
| `pages` | rendered pages that have no extractable text or carry a figure caption, plus the raster images of every other page |

`pages` is the recommended setting for a datasheet catalogue. It is never set automatically.

**Filters** (both modes): at least 128 pixels on each side, aspect ratio at most 8:1, a stored stream of at least 1 KiB
and one byte per 512 pixels (blank and decorative images compress to less), de-duplicated by sha256 within the document, at most
`EAP_KB_IMAGE_MAX_PER_DOCUMENT` (64) images and `EAP_KB_IMAGE_MAX_BYTES_PER_DOCUMENT` (20 MiB) per document, at most
2 MiB per image. Rendered pages are PNG at 144 dpi, at most 2,048 pixels on the long side.

**No image decoder is needed for `embedded`.** A JPEG stream is stored as it is (its metadata segments removed, its size
read from the frame header). A Flate raster (RGB, gray, ICC or indexed; a soft mask is flattened onto white) is
written as PNG with the standard library. Other encodings (CCITT, JBIG2, JPEG 2000, CMYK) are counted as skipped.

**Rendering** uses `pypdfium2` (Apache-2.0 or BSD-3-Clause; PDFium is BSD-3-Clause). PyMuPDF is AGPL and is not used.

## Sandbox and isolation

Images are extracted by a second sandbox child (`extractor: "pdf_images"`), with the same limits as text extraction
(CPU, address space, file size 0, output cap, wall timeout, concurrency). The text is extracted first and committed
first: whatever happens to the images (a crash, a limit, a missing blob store), the document still ingests its text.
Rendering stops early, keeping what it has, when it has used 75 % of the CPU limit.

The ingest run reports the images as one `ingest_progress` event (`phase: images`, the count, what was skipped and a
`warning` code). If the provider refuses or keeps failing an image batch, the version's images are dropped and the ingest
completes with its text. A reindex does not drop anything: it fails and can be retried.

PDFium is native code, which the interpreter audit hook cannot contain. Before it loads the library, the rendering child
therefore restricts itself in the operating system (`eap_knowledge.isolation`):

- **Linux:** `PR_SET_NO_NEW_PRIVS` and a seccomp filter that refuses sockets, `execve`, new processes (threads are
  allowed), signals to other processes, `ptrace`, `io_uring`, every open for writing and every file-system change.
- **macOS (development):** a `sandbox_init` profile denying network, file writes, fork and exec.

Rendering needs Linux (x86_64 or aarch64) or macOS. The filter's call numbers were checked against the kernel headers.

If the restriction cannot be installed, nothing is rendered (warning `render_unavailable`); raster images and text are
unaffected. Tests make a native `socket()` and a native write fail from inside the child.

## Storage

- Bytes go to the blob store (`EAP_BLOB_*`, R2 in production) under `kb-images/{tenant}/{knowledge base}/{sha256}`.
  The key is content-addressed, so one image is stored once per knowledge base.
- Rows are `kb_chunks` rows with `kind = 'image'` (migration `0055_kb_images`), so versions, generations, reindex,
  progress, caps and cascades work as for text. `image` (JSON) holds `sha256`, `media_type`, `size`, `width`,
  `height`, `page`, `bbox` (PDF points, when known), `source` (`embedded` or `page`) and `caption` (the page's
  `Figure N.` lines, else its heading). `content` is the caption.
- `kb_documents.image_extraction` records which version had images extracted, with which stamp (`pages:1`).
- Deleting a knowledge base deletes its image blobs. Deleting one document leaves its blobs (another document may share
  them); a sweep of unreferenced blobs is left for later.

## Embedding

The knowledge base's own model and dimensions, so a text query and an image share one vector space. Each image is one
request in the gateway's native form, and only that form:

```json
{"model": "...", "input": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}]}
```

The caption is not sent: the vector depends only on the picture, so an image shared by many documents is embedded once
per knowledge base (the embedding cache is keyed by the image's hash). Its caption is already searchable in the text
chunk of the same page. Text chunks stay plain strings in their own requests. A batch holds one kind of chunk, at most
8 images, with the ingest's usual retry, rate-limit backoff, usage row and events.

**Which models take images** is declared with `EAP_IMAGE_EMBEDDING_MODELS` (default: the scripted `test:*` models). It
is a separate variable rather than a new marker in `EAP_ALLOWED_EMBEDDING_MODELS`, which an older worker running beside
a new release could not parse. Without it: turning images on, or reindexing a knowledge base that has image chunks to
such a model, is 422 / 409 `image_model_required`, and an ingest skips images.

Image tokens count against `EAP_KB_MAX_INGEST_TOKENS` as an estimate (`width * height / 1024`, 1 to 4,096). A gateway
that reports no usage for images leaves the usage row unmeasured, as for text.

## Retrieval

- Search runs the text query as before and, only where a searched knowledge base has image chunks, an image query.
  Images get at most a quarter of the result (at least 1): they are not ranked against text, whose cross-modal
  scores run much higher, and a reference's `min_score` does not apply to them. The same picture appears once.
- An image hit in `retrieve` and `knowledge.search` has `kind: "image"`, its caption, document and page, and a link:
  `GET /api/v1/knowledge-bases/{id}/images/{sha256}`. The route needs read access to the knowledge base, serves only an
  image that an active chunk of it references, and answers 404 otherwise. The link survives re-ingest and reindex.
- Agents get the caption and the link. A model listed in `EAP_VISION_MODELS` (default none) is also offered
  `view_knowledge_image(image)`, which attaches the picture of an image source to the conversation, as chat attachments are.
  The bytes are not stored in the run's messages: history keeps a short note instead.
- Studio's search tab shows image hits with thumbnails.

## Sample

The same eight datasheets, default limits:

| Mode | Images | of which rendered pages | Bytes | Embedding requests |
|---|---|---|---|---|
| `embedded` | 11 | 0 | 0.7 MB | at most 11 |
| `pages` | 138 | 134 | 28.5 MB | at most 138 |

In `pages` mode that is about 17 images and 3.6 MB per datasheet, and under 6 seconds of sandbox time each on a
laptop. Run the estimate on the real catalogue before enabling it.

## Turning it on for a catalogue

Each step after the estimate can be done in Studio (the knowledge base's **Settings** tab), through
[MCP control](../mcp-control.md) with an API key that has the `manage` scope, or over REST (a person's request only).

1. Add the embedding model to `EAP_IMAGE_EMBEDDING_MODELS`. `GET /api/v1/knowledge-bases/{id}` and the `kb.get`
   tool then answer `image_capable: true`; until then Studio shows why the controls are off.
2. Estimate, in the worker (reads documents, writes nothing):
   `python -m eap_worker.kb_image_estimate --tenant <id> --knowledge-base <id> --mode pages [--sample 50]`
   It prints documents, images, bytes and embedding requests (extrapolated when sampled).
3. Turn images on. New and changed documents (by hash) now get images; a knowledge base source needs no change,
   because its documents are ingested with the knowledge base's settings.
   - Studio: **Images in PDFs** → **Pages and images** → **Save**.
   - MCP: `kb.update` with `{"kb_id": "...", "pdf_images": "pages"}`.
   - REST: `PATCH /api/v1/knowledge-bases/{id}` with `{"pdf_images": "pages"}`.
4. To add images to documents already there, re-extract the outdated ones. This selects the documents whose active
   version was not processed with the current image setting (or by the current extractor), and no others. Their text
   embeddings are reused from the cache.
   - Studio: **Re-extract outdated documents** (it shows the count before starting).
   - MCP: `kb.reextract` with `{"kb_id": "..."}` (`only_outdated` defaults to true).
   - REST: `POST .../reextract` with `{"only_outdated": true}`.

Turning images off stops new extraction; existing image chunks stay until their documents are re-extracted. A
re-extract of the outdated documents does not select a document for that alone: re-extract them all
(`only_outdated: false`, over MCP or REST) to drop their images.

## Not covered

Image uploads as documents, image queries, stored thumbnails, OCR, a per-image price and a sweep of orphaned blobs. A
scanned PDF with no text layer still fails its ingest, as before, even in `pages` mode.

While workers of an older release run beside a new one, a reindex they execute copies image chunks as plain text chunks.
