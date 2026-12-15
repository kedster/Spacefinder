# SpaceFinder evidence transfer v1

**Status:** proposed wire contract for [SpaceFinder #13](https://github.com/kedster/Spacefinder/issues/13), not an enabled connector. Contract: `spacefinder-evidence-transfer/1.0.0`. Schema: [`urn:spacefinder:evidence-transfer:1`](spacefinder-evidence-transfer.v1.schema.json) (JSON Schema 2020-12).

## Responsibility and approval

SpaceFinder produces evidence from an approved scope. A receiving app independently validates, stages, imports, queries and stores it. Neither app reads the other's database, modifies its records, or requires it to run. This contract does not change native search, source enrollment or the existing local RDF export.

Export is disabled by default. Source enrollment alone grants no transfer. An owner-controlled policy binds the approved source, purpose, recipient, fields, and expiry or revocation. A filter may narrow but never widen the approved projection. The producer must include every eligible item in a completed approved projection, not just a sample or the first page. Credentials, configured locations, raw paths and original files are not wire data.

**First profile:** `inventory-name-v1` exports only the reviewed inventory Name as `fieldId: "name"`, typed text, inventory extractor and observed provenance. An approved value is not an automatic copy of an original filename or locator. `approved-metadata-v1` is reserved for a separately reviewed field map; the schema does not authorize it. No excerpts, content, inferred values, or model input in the first profile.

## Wire rules

| Object | Required behavior |
| --- | --- |
| Header | `schemaVersion`, `producer`, `sourceId`, `scope` (`scopeId`, `policyRevision`, `profile`), and `snapshotId` bind every manifest and page to one approved immutable snapshot. IDs and revisions are opaque and contain no paths. |
| Manifest | `kind: "manifest"`, `snapshotStatus: "completed"`, state, mode, base snapshot or null, completion time, exact event count, ordered page digests, and snapshot digest. A completed full snapshot with zero eligible events is `empty`. A no-op delta is not empty. |
| Page | `kind: "page"`, the same snapshot headers, contiguous zero-based `pageIndex` and global event ordinals, at most 100 events, `nextCursor` (null at the last page), and page digest. An opaque cursor is bound to the selected scope/snapshot and is not an access grant. |
| Evidence | An upsert has stable record and evidence IDs, their opaque revisions, field identity, typed value, provenance, and evidence digest. A new revision does not change the record ID. Retain IDs across a move only when continuity is proven. Don't infer identity from a filename. |
| Unavailable | `kind: "unavailable"` contains no rows, counts, tombstones or source details. Unknown or denied scopes must not confirm source existence. Offline, failed, stale or incomplete sources do not imply deletion or empty. |

Use SHA-256 over UTF-8 [RFC 8785 canonical JSON](https://www.rfc-editor.org/rfc/rfc8785). The evidence digest covers this ordered tuple: schema version, producer, source ID, scope ID, policy revision, record ID/revision, evidence ID/revision, field ID, typed value and provenance. The page digest covers the page excluding `pageDigest` and `nextCursor`. The snapshot digest covers the manifest excluding `snapshotDigest`, including its ordered page digests. Digests prove integrity; a separately trusted authority must prove scope and recipient. Validate JSON with unique object keys, exact supported schema/profile, contiguous indices, expected counts and digests. Do not promote a partial, mixed, replay-conflicting or out-of-policy snapshot.

## Repeated scans and rebuilds

Export only from a completed scan under the current source and policy. Run the same approved index twice: unchanged records and evidence retain their opaque IDs and revisions. A subsequent completed snapshot has a new snapshot ID; update only the revisions for values that actually changed. Use a generated three-record fixture that leaves one record unchanged, edits one approved value and removes or redacts one previously exported item.

A missing, offline, interrupted or incomplete scan never becomes an empty snapshot and never replaces the last complete export. For verified deletion or redaction, a delta may carry a tombstone only for evidence previously visible under that same approved scope; it carries no old value. Policy withdrawal invalidates affected evidence without requiring an unauthorized tombstone. After multiple completed generations, a clean receiver rebuilds from the current authorized full snapshots with the same eligible identities, revisions and canonical evidence digests as an incrementally maintained receiver. It must not need old deltas, the producer database, or revoked evidence.

## Producer handoff and acceptance

Publish a complete, immutable full snapshot as one private, owner-local artifact first. Stage manifest and pages privately, validate the complete set, and expose the completed set atomically. No endpoint, scheduler, or automatic send is introduced here. A receiver may retain a still-approved previous snapshot as explicitly stale; revocation invalidates affected data regardless of whether a new snapshot arrives.

Delta support requires a verified base under the same source, scope and policy. A tombstone refers only to previously approved evidence and its previous revision, with reason `removed` or `withdrawn`; it never carries an excerpt or new information. Only a complete full snapshot can demonstrate absence under the same policy. Never use outage or a revoked grant as a deletion signal.

Use generated fixtures to prove default-deny, a complete approved subset across multiple pages, deterministic replay, rejection of duplicate/changed/foreign/missing pages, empty versus unavailable, and interruption before publish. Prove exact-base replay and authorized tombstones separately before enabling deltas.
