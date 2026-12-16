# Changelog

## 1.0.1 — Astra 6.3 audit

### Breaking changes

None for complete inventories. The CLI, Python API, database schema and snapshot format are unchanged. Older catalogs with contradictory observations can now return `unavailable` during publication or verification. Run an authorized inventory-only refresh to replace those observations before retrying.

### Inventory validation

- Fixed a coverage check that could overlook a second, conflicting extraction status when the observation count matched. Each file must have one matching inventory name and one `inventory_only` status. SpaceFinder checks both before committing a refresh and again when reviewing or exporting stored records.
- Added regression tests for missing, partial and conflicting statuses. They check that a failed refresh preserves the previous inventory and export, and that conflicting stored observations block publication.

### Replay tests

The [issue #13](https://github.com/kedster/Spacefinder/issues/13) fixture now applies an explicit removal and rename to the previous receiver state before comparing it with a clean rebuild. This prevents the expected result from supplying the list of changes. The fixture also rejects an incorrect base, scope, record identity or removal revision, an unavailable snapshot and a missing removal. Runtime exports remain full snapshots only.

## 1.0.0 — Astra 6.3 audit

### Breaking changes

- **Inventory-only folder refreshes now reject incomplete results.** A linked or unsupported entry, missing or ambiguous file identity, or interruption can fail the refresh. A failed first attempt reports `error`. After a successful refresh, a failure leaves the previous snapshot in place and reports `stale`. This prevents partial coverage from appearing to be a completed inventory.
- **Whole-path exclusions now apply before entry metadata is read** during these refreshes. An excluded root blocks refresh. Restoring a path pruned from the completed inventory requires another successful refresh before Name-only publication can resume.

### Upgrading an existing catalog

Opening the catalog through Context Sources adds tables for coverage, identities, grants and reviewed revisions. A pre-upgrade inventory lacks the evidence needed for publication. Complete an authorized inventory-only folder refresh, review the names and issue a grant before publishing. Existing enrollment does not authorize transfer.

### Name-only exports

- Added a [local producer](context/evidence_transfer.py) for [issue #13](https://github.com/kedster/Spacefinder/issues/13) using the Name-only profile from [draft #14](https://github.com/kedster/Spacefinder/pull/14). It reads a completed catalog and writes a private, versioned JSON Lines snapshot. Native search and the existing RDF export commands are unchanged.
- Persisted opaque identities separately from path-derived catalog keys. Consecutive inventories retain IDs when file identity matches. An observed name change updates the revision and requires owner review. An item that disappears from a completed inventory gets a new identity if it returns.
- Added page and snapshot checks so an interrupted, altered or conflicting export cannot overwrite an existing artifact. Verified empty snapshots and unavailable results have distinct meanings.
- Added generated tests for repeat publication, grant expiry and revocation, exclusions, failed refreshes, tampered pages and clean rebuilds. Incremental replay and tombstones are exercised only in tests.

1.0.0 was the first recorded application version. The evidence schema remained at `1.0.0` and the native SQLite schema at `2`.
