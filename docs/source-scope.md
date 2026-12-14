# Source scope

| Included | Role |
|---|---|
| native/ | Native desktop and CLI scanner, index and search, report, scheduling helpers, and its automated fixtures |
| context/ | App-side context catalog, source selection, read-only adapters, RDF export and tests. The standalone context CLI does not install or operate an RDF service. |
| config/ | Placeholder-only app settings shapes |
| docs/disaster-recovery.md and tools/scratch_restore.py | Native SQLite recovery plan and synthetic scratch verifier |

The installed native entry point is kept separate from the context distribution. The original context build can hook its source picker into its own desktop menu; the standalone first-party context source and CLI are present here, not implicitly attached to the native menus. No separate experimental user interface is included.

Not included: any graph engine, publishing or orchestration pipeline, stores, graph content, queries with personal data, private runtime settings, user photos or documents, generated indexes and exports, vaults, third-party runtime binaries, or legacy repository histories. Source presence is not a license grant. No third-party bundle or license assertion is supplied; the maintainer should complete the release and licensing review before publication.
