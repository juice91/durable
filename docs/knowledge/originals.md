# Where document originals live

A knowledge base keeps the original of every document: the file as it was uploaded or synced. A new document keeps it
in the database, in `kb_documents.content`. **Nothing moves it to the blob store by itself**: you start that, with the
move command [below](#moving-originals-to-the-blob-store). Chunks, embeddings and metadata always stay in Postgres, so
search never reads the store.

The blob store is the one chat attachments and knowledge base images use (`EAP_BLOB_BACKEND`, see
[configuration](../configuration.md)). A moved document is stored like this:

| | |
|---|---|
| Key | `kb-originals/{tenant}/{knowledge base}/{SHA-256 of the bytes}`. Documents with the same bytes in one knowledge base share one blob. |
| Bytes | Raw, as uploaded (a PDF is stored as the PDF, not base64). |
| Row | `kb_documents` records the key, the size and the SHA-256. A read checks both. |
| Order | The key is registered, then the blob is written, read back and compared, and only then does the row name it and lose its column. A failure between leaves an unused blob, never a document without its file. |

Moved and unmoved documents work side by side: the column is used when it has a value, else the blob. When a moved
document gets new content (a newer revision from a sync, or an upload that changes it), the new bytes go in the column,
the blob reference is cleared in the same statement, and the next run of the move takes them.

**One directory for `fs`.** With `EAP_BLOB_BACKEND=fs` (the default), the API, every worker and the move command must
see the same `EAP_BLOB_DIR`: the command writes an original and the others read it. `compose.yaml` shares a volume and
`scripts/dev-up.sh` sets one directory. With more than one machine, use `s3`.

## When the store fails

This concerns moved documents only; uploads and syncs do not use the store for originals.

| Code | When |
|---|---|
| `original_unavailable` | The store did not answer, or returned other bytes than recorded. Reading the content answers 503; an ingest run fails after retrying. Try again. |
| `original_missing` | The blob is not there. Reading the content answers 503 as well. Restore it from a backup, or delete the document and upload it again (uploading the same bytes over it changes nothing), then reingest. |

## Deletion

Deleting a document or a knowledge base, or replacing a version, does not delete a blob at once: a database restored
from a backup must still find its files. A daily sweep (`eap.kb_original_sweep`) marks the blobs no document names
and deletes those that have been unnamed for `EAP_KB_ORIGINAL_RETENTION_DAYS` (default 30). A blob named again in the
meantime stays. `EAP_KB_ORIGINAL_SWEEP_SCHEDULE=off` deletes nothing.

The count starts when the sweep first sees a blob unnamed, so up to a day after the delete. The default covers the
backups the deployment manifests keep (7 days) and the backup script's own default (30 days). **If you keep database
backups longer, raise the setting to more than the age of the oldest backup you would restore.**

The sweep deletes only blobs it registered itself; it never lists the bucket or the directory.

## Moving originals to the blob store

The upgrade moves no data.

1. Back up, and check that the API and the workers see the same blob store.
2. Deploy. Check that an upload ingests.
3. Make sure no API or worker of an earlier release is still running: they cannot read a moved document.
4. Count: `python -m eap_worker.kb_originals_move` (in a worker container; add `--tenant <id>` for one tenant).
5. Move: the same command with `--apply`. It needs `EAP_BLOB_BACKEND` set in its environment, also for `fs`, the
   default: without it the command changes nothing and exits with status 2.

Run it again whenever you want the documents added since to move too.

For each document the command writes the blob, reads it back and compares size and SHA-256, and only then, if the
document has not changed meanwhile, clears the column. A document that fails the check keeps its column, is counted,
and makes the command exit with status 1. Documents an ingest is working on are skipped. It prints counts, never
content; it can be stopped and run again.

On a synthetic set of 906 documents (1.4 GB of originals) on `fs`, on a laptop, the move took under a minute and held
one document in memory at a time. A remote object store is slower.

**Disk space.** Clearing the column leaves dead space in `kb_documents`. `VACUUM` (autovacuum does it) makes it
reusable and can give trailing free space back to the disk: on the synthetic set it shrank the table from 1.9 GB to
21 MB. Live rows near the end of the table stop that. A full rewrite (`VACUUM FULL kb_documents`) always returns the
space, but holds an `ACCESS EXCLUSIVE` lock for its whole run: uploads, ingest **and search** wait, because search
reads the table. It also needs free disk for the new copy. It is not run for you.

### Rolling back

An earlier release keeps working on documents that hold their original in the database. It cannot read or re-ingest
the originals of documents you have moved: their content reads as empty there. Search keeps working, because it reads
chunks. Nothing is lost, and the documents are readable again once you go forward. A moved document that the earlier
release uploads again is read from the database, and the next move takes it to the blob store.

## Moving originals from a workflow

The tool `kb.originals.move` makes the same moves as the command, one bounded batch per call, so a workflow can
move originals after a sync or on a schedule. Only a workflow tool step can call it: an agent definition that names
it is refused, and so is a tool test run.

| Input | |
|---|---|
| `knowledge_base_id` | required, and a literal in the step |
| `source_id` | only the documents that source's records point at |
| `document_ids` | only these documents (at most 100) |
| `max_documents` | the most documents one call walks: 1 to 200, default 100 |
| `after` | the previous call's `next_after` |

It returns counts and a cursor, never a key, a name or content: `moved`, `already_moved` (in the blob store before
this call), `busy` (an ingest is working on it), `changed` (it changed while it was copied), `failed` (it keeps its
column), `remaining` (documents of the scope still in the database), `bytes_freed`, `bytes_stored` and `next_after`,
which is null once the walk passed every document.

Publishing a workflow with this step, restoring a version that has it, and approving a card that publishes it need
`edit` on the named knowledge base and tenant admin. Running a published one needs what running any workflow needs.

Errors: `knowledge_base_not_found`, `source_not_found`, `blob_backend_not_set`, and `original_unavailable` when the
store does not answer (a write or read is tried three times, and two documents failing in a row end the step). One
document that fails only counts in `failed`.

A call starts no document after 120 seconds and gives one write or read 30 seconds, so it ends within 180 seconds.
A deploy or a crash that cuts it off makes the run call it again from the same cursor: what moved is not moved
twice.

[The example](../../examples/workflows/kb-originals-move.json) syncs a source, waits for the sync, moves batch by
batch until `next_after` is null and returns the counts. Put your knowledge base's id in the move step. Its loop:

<!-- example: kb-originals-move.json /spec/steps/2 -->
```json
{
  "id": "move_all",
  "type": "loop",
  "max_iterations": 100,
  "on_max_iterations": "exit",
  "state": {
    "after": null,
    "totals": {
      "moved": 0,
      "busy": 0,
      "changed": 0,
      "failed": 0,
      "bytes_freed": 0,
      "bytes_stored": 0,
      "remaining": 0
    }
  },
  "carry": {
    "after": {
      "$ref": "steps.move_batch.output.next_after"
    },
    "totals": {
      "$ref": "steps.add_counts.output.result"
    }
  },
  "until": {
    "op": "eq",
    "left": {
      "$ref": "steps.move_batch.output.next_after"
    },
    "right": null
  },
  "body": {
    "start": "move_batch",
    "steps": [
      {
        "id": "move_batch",
        "type": "tool",
        "tool_id": "kb.originals.move",
        "input": {
          "knowledge_base_id": "00000000-0000-0000-0000-000000000000",
          "source_id": {
            "$ref": "input.source_id"
          },
          "max_documents": 200,
          "after": {
            "$ref": "loop.move_all.state.after"
          }
        },
        "next": "add_counts"
      },
      {
        "id": "add_counts",
        "type": "tool",
        "tool_id": "json.query",
        "input": {
          "data": {
            "seen": {
              "$ref": "loop.move_all.state.totals"
            },
            "batch": {
              "$ref": "steps.move_batch.output"
            }
          },
          "expression": "{moved: sum([seen.moved, batch.moved]), busy: sum([seen.busy, batch.busy]), changed: sum([seen.changed, batch.changed]), failed: sum([seen.failed, batch.failed]), bytes_freed: sum([seen.bytes_freed, batch.bytes_freed]), bytes_stored: sum([seen.bytes_stored, batch.bytes_stored]), remaining: batch.remaining}"
        }
      }
    ]
  },
  "next": "ret_counts"
}
```

At most 100 batches of 200 run in one go (20,000 documents); run it again for more. `workflow.run.wait` waits at
most 300 seconds, and the ingests of a sync finish later than the sync run itself, sometimes by hours. Documents
still being ingested are counted as `busy` and move on the next run, so run the workflow on a schedule instead of
making it wait.

## Backups

A database backup does **not** contain the originals you have moved to the blob store. Back up both:

- **`fs`:** the directory `EAP_BLOB_DIR` (the `blobs` volume of the
  [Compose quickstart](../quickstart-compose.md#back-up-and-restore)). Copy it after the database, so it holds at
  least every file the database names.
- **`s3`:** the bucket. Use the provider's replication or a scheduled copy to another bucket or account if losing the
  bucket is a risk you must cover. Object storage being durable does not protect against deleting the bucket or losing
  its credentials.

**After a restore.** A restored database finds the originals it names as long as the backup is younger than the
retention. Blobs written **after** the backup was taken are in the store but the restored database does not know them:
no document names them and the sweep never deletes them. They only take space. To find them, list the store under
`kb-originals/` and compare with the keys the database knows:

```sql
SELECT blob_key FROM kb_original_blobs;
```

A listed key that is not in this result is from after the backup. Keep them until you are sure you will not restore a
newer backup, then delete them with your storage tool.
