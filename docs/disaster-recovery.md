# Disaster recovery plan

## Ownership and recovery target

The Spacefinder maintainer owns the runbook, backup review and go/no-go decision. The operator responsible for the affected storage authorizes source access and verifies that the recovered index points to the intended sources. Do not infer an on-call schedule or approval from this plan.

Restore the smallest service first: read-only search over the native SQLite index. It needs the compatible application release or Python runtime, the selected SQLite snapshot, and a writable scratch directory. The desktop UI additionally needs Tk. An index-only query can be tested without mounting the original sources; a file-open or rescan requires access to explicitly approved sources. Source backups can be restored without Spacefinder.

| Component | What to protect | Recovery target (proposed, not measured) |
|---|---|---|
| Original files | Independent versioned backups, inventory and checksums, source identifiers and restoration permissions. Spacefinder is not a file backup. | Follow the source owner's approved downtime and data-loss limits. Until documented, report both as unknown. |
| Search index | Transaction-consistent SQLite snapshots, app version, scan settings/targets, and saved searches/preferences if used. Treat even metadata as private. | Plan for four hours to read-only search and up to 24 hours of index changes lost; validate with representative-size drills before adopting. |
| Optional context graph | Separate consistent graph backup, schema and validation shapes, graph configuration without secret contents, publisher checkpoints, and stable-ID mappings, once those components have a release contract. | Untimed and unproven. Do not assume the SQLite restore recovers the graph. |

Keep checksums, timestamps and restore instructions with backups in a location independent of the primary index. Capture secrets through an approved mechanism, never as part of the public runbook. Verify retention and test backups periodically. Use the built-in SQLite snapshot or another supported SQLite backup operation. Copying only an open SQLite database can lose committed transactions still held in its write-ahead log. Verify optional settings/search files separately; the index snapshot does not restore them.

## Restore and rollback

1. Confirm the incident scope, identify the last known good backup by date and checksum, and keep the existing source files and broken index untouched. Do not run a discovery scan, trigger outbound jobs, or change access.
2. In a disposable location, install the compatible release and restore a copy of the SQLite snapshot to a distinct database. Run SQLite integrity_check. Keep scheduled scans, watchers and publisher jobs off. Check stable names/IDs, known-positive and known-negative queries, and record counts against the backup receipt. If the index is missing and source access is later authorized, a scoped rebuild from the preserved files is an alternative, not a replacement for source backup.
3. Recover the graph independently only when a tested adapter, restore artifact, and expected result set exist. Restore into a disposable store, validate schema and provenance, then repeat known graph queries. Do not replay ingestion or outbound jobs to repair a graph. Treat the graph as unavailable if these checks cannot be run.
4. Record what was restored, validation checks, elapsed time, gaps, and approval. Do not switch an installed instance or point it at the scratch files as part of a drill. For an authorized future cutover, preserve the pre-change release, paths and index/graph pointers. If integrity or the comparison queries fail, keep or return to the prior known-good pointers, keep original files untouched, and take the failed copy out of use.

## Last verified drill

2026-12-14, isolated native application source and synthetic files only. A crawler built an index, the application created its SQLite snapshot, and SQLite restored it into a new database. SQLite integrity passed. The same search returned one expected text file and excluded the binary, and the two exports matched byte for byte. Both synthetic source files retained their SHA-256 hashes.

| Observed operation | Elapsed |
|---|---:|
| Fixture scan | 204 ms |
| Application snapshot | 206 ms |
| Restore to scratch and SQLite integrity check | 4 ms |
| Known query on original index | 354 ms |
| Same query on restored index | 188 ms |

Reproduce: run Python on tools/scratch_restore.py with the path to an isolated Spacefinder Python entry point as its argument. The test creates and removes its own temporary files. These figures are fixture timings, not production downtime. Production backup recency, database scale, permissions and release recovery remain unverified. Graph restore is **untested**: the native SQLite snapshot has no release-bound graph adapter, graph backup fixture or expected graph query set.

## Open work

E-book discovery and PDF review (#2) are queued, not tested or implemented by this drill. Before shipping, identify any non-rebuildable review decisions and prove their backup and restore. Rebuildable metadata or thumbnails should not require restoring or moving the original PDFs.
