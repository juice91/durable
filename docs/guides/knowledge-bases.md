# Knowledge bases

A knowledge base stores documents as searchable chunks. Agents search it with the `retrieve` tool and cite what they
found. Extraction, chunking, embedding and indexing run as a durable workflow, which resumes from the last committed
batch after a restart.

Knowledge bases need an embedding model: set one up in [Model providers](model-providers.md) and allow it with
`EAP_ALLOWED_EMBEDDING_MODELS`.

## Add documents

In Studio, open **Knowledge**, create a knowledge base and upload files or paste text. Supported formats: Markdown, PDF,
reStructuredText, YAML, JSON, HTML and plain text. Through the API:

```sh
curl -X POST "$API/api/v1/knowledge-bases" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name": "Product docs", "embedding_model": "openai:text-embedding-3-small", "description": "Manuals and FAQs"}'

curl -X PUT "$API/api/v1/knowledge-bases/$KB_ID/documents/faq" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"mime_type": "text/markdown", "title": "FAQ", "content": "# FAQ\n\nTo reset your password, ...",
       "source_url": "https://docs.example.com/faq"}'

curl -X POST "$API/api/v1/knowledge-bases/$KB_ID/search" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"query": "How do I reset my password?", "top_k": 5}'
```

PDF content goes in `content_base64`. To upload a whole directory, use the
[import script](../knowledge-import.md).

A Bot with the `operations.propose` tool can propose `kb.document_upload` as a card. It never sends the content: you upload
the file in Studio, pick it on the card (PDF, plain text, Markdown or JSON, within the knowledge base's limit) and approve,
and the platform reads it once and discards the upload. See [Operations as cards](../agents/operations.md).

## Attach it to an agent

Add the knowledge base in the agent editor's knowledge step. Each reference has `top_k` (1 to 20, default 8) and may set
a minimum score and a metadata filter. An agent can use up to 8 knowledge bases.

## How search finds chunks

A search ranks chunks by the cosine distance between their embedding and the query's. It does this in one of two ways,
and decides for each search:

- **Exact**: every chunk the search can return is compared with the query. Nothing is missed. This is used when those
  chunks (the active content of the knowledge bases, after the metadata filter) number at most
  `EAP_KB_EXACT_SEARCH_MAX_CHUNKS` (20,000 by default).
- **Vector index**: above that number, the HNSW index answers. It is much faster on a large set and it is
  **approximate**: it can miss some of the nearest chunks.

Exact search takes time in proportion to the number of chunks; the index takes a few milliseconds. A lower
`EAP_KB_EXACT_SEARCH_MAX_CHUNKS` makes searches of middle-sized sets faster and less exact. `0` turns exact search off.

## Keep it in step with a source

A **source** binds a connection to a knowledge base and is synced by a workflow that you can schedule. The GitHub
adapter is built in ([GitHub source](../providers/github.md)); other providers are plug-ins
([provider packages](../providers/index.md)).

## Images in PDFs

A knowledge base can also index the figures of its PDFs (off by default), so a text query finds a diagram or a plot:
see [Images in knowledge bases](../knowledge/images.md).

The original of every document is kept in the database. You can move originals to the blob store with a command; see
[Where document originals live](../knowledge/originals.md), including what to back up then.

## Change the embedding model

**Reindex** re-embeds the whole knowledge base. Run the dry run first: it estimates tokens and cost.

## Limits

- A text upload is capped at `EAP_KB_MAX_DOCUMENT_BYTES` (5 MiB by default).
- YAML and JSON are capped at `EAP_KB_MAX_STRUCTURED_BYTES` (2 MiB by default), and never above the text cap.
- A PDF is capped at `EAP_KB_MAX_BINARY_BYTES` (25 MiB by default).
- `GET /api/v1/knowledge-upload-limits` answers the three caps in force (`text_bytes`, `structured_bytes`,
  `binary_bytes`). Studio's upload sheet states and pre-checks these.
- Each ingest run has a token budget, `EAP_KB_MAX_INGEST_TOKENS`.
