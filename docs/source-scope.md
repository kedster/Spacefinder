# Source scope

| Included | Role |
|---|---|
| native/ | Native desktop and CLI scanner, index and search, report, scheduling helpers, and its automated fixtures |
| context/ | App-side context catalog, source selection, read-only adapters, RDF export and tests. The standalone context CLI does not install or operate an RDF service. |
| config/ | Placeholder-only app settings shapes |
| docs/disaster-recovery.md and tools/scratch_restore.py | Native SQLite recovery plan and synthetic scratch verifier |

Open **Sources → Manage sources…** in SpaceFinder to enroll and manage sources. Opening the manager does not refresh a source or authorize publication. It uses a separate `<index-stem>.context-sources.sqlite` catalog beside the native index. Both builds include the source manager, adapters and **Sources → Export and replay**. The desktop offers Name-only V1, local multi-index snapshots and changes, and offline replay. The receiving RDF service runs separately.

Not included: any graph engine, publishing or orchestration pipeline, stores, graph content, queries with personal data, private runtime settings, user photos or documents, generated indexes and exports, vaults, third-party runtime binaries, or legacy repository histories. Source presence is not a license grant. No third-party bundle or license assertion is supplied; the maintainer should complete the release and licensing review before publication.
