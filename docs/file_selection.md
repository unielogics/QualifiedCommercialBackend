# Document selection metadata and ordering

File pickers search the filename and can order by newest or oldest upload. The
following staff candidate APIs apply search and date order before pagination:

| Endpoint | Search | Date ordering | Item metadata |
| --- | --- | --- | --- |
| `GET /servicing/loans/{loan_id}/contract-files` | `search` | `sort=newest\|oldest` (default newest) | `id`, `file_name`, `created_at`, `preview_path` |
| `GET /capital/admin/loans/{loan_id}/document-candidates` | `q` | `sort=newest\|oldest` (default newest) | Existing fields plus `preview_path` |

Both retain their existing `offset`/`limit` bounds, eligible document filters,
loan/profile scope and role checks. Ties use the file ID for stable pagination.

`created_at` is the stored BucketFile creation/upload reservation time, not a
quote date, financial reporting period, version number or last-modified time.
Bucket files, readiness evidence and the closing payoff source catalog already
expose this value. It is also present on financial-workspace `evidence`,
collateral `source_file_options`, NOI review `sources`, and evidence-file email
attachment options. Earnings selection sources expose the same provenance as
`document_created_at`. Missing legacy provenance remains null.

Legacy `GET /documents` and `GET /documents/vault/{loan_id}` expose optional
`file_name`, `uploaded_at`, `content_type` and `preview_path`. The first three
come only from the exact current DocumentFileVersion whose document ID and S3
key match the selected document binary. `uploaded_at` is its recorded upload
completion time. Legacy baselines keep unknown filename/upload metadata; their
request/received dates are never presented as upload times. Metadata is loaded
in one batch, without per-document queries or workflow creation.

Preview paths return short-lived inline URLs through existing file/loan scope.
The exact profile evidence URL response includes `file` metadata (`id`,
`file_name`, `content_type`, `size_bytes`, `created_at`, `content_hash`) alongside
its existing URL and optional spreadsheet preview. Primary-bucket ownership
permits this read without assembling the all-file analysis inventory; linked
external sources still require explicit inventory authorization. Previewing
identity-conflicted or rejected-analysis evidence does not accept its contents.
`GET /documents/{document_id}/preview` accepts no arbitrary storage key and pins
the current storage version when recorded. A mismatching current-version
pointer, unavailable binary or inaccessible loan returns 404. Its additive
`file` object includes the exact current binary's filename, MIME type, actual
upload completion time, content hash and document version number, so a
replacement received after listing cannot leave the preview labelled with the
previous binary's metadata. Legacy upload completion time remains unknown.
Selecting or
previewing a document does not send it or change a draft.

## Row editor response work

Balance and payoff saves still generate/store the immutable PDF and publish its
accepted version in the save transaction. They skip the unused FinancialWorkspace
response assembly using the internal `include_workspace=False` option, then
return the same narrow receipt and current cockpit. All other publication callers
retain their full workspace response by default. Payoff reads reuse the accepted
balance state already loaded in the same request. Source/conflict checks, quote
authority, publication hooks and atomicity remain unchanged.
