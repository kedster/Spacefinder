# Spacefinder

Spacefinder is a native file and storage discovery application. The optional app-side context tools index explicitly selected sources and can export RDF for an external consumer. This repository contains no graph server, database contents, source files from scans, configured services or production connections.

## Run locally

- Native UI: python native/spacefinder.py --db PATH_TO_YOUR_PRIVATE_INDEX
- Native scan and queries: python native/spacefinder.py --db PATH_TO_YOUR_PRIVATE_INDEX --help
- Context scanner and RDF exporter: python context/context_cli.py --db PATH_TO_YOUR_PRIVATE_CONTEXT_CATALOG --help
- Optional, explicitly enrolled context sources: python context/context_sources.py --db PATH_TO_YOUR_PRIVATE_CONTEXT_CATALOG --help

Use separate SQLite paths for native file usage and context catalogs. Choose scan roots explicitly. Store both indexes and any exports outside the repository. RDF exports are private output; only transfer an intentionally selected projection into a separately configured consumer. Native search does not require a graph store.

See the proposed [SpaceFinder evidence transfer V1 contract](docs/contracts/spacefinder-evidence-transfer.v1.md) for the separately approved portable snapshot boundary. The contract is not a running connector.

Python 3.10 was used for testing. Tk is required for the desktop app. Pillow supports image analysis, FFmpeg is external for relevant video functions, and individual document adapters use locally installed document libraries or tooling. The optional read-only MySQL source needs mysql-connector-python and explicitly provisioned view rights. No dependencies are bundled. The placeholder configs in config/ include the native display-preference shape and the optional MySQL source input shape. For MySQL, use a privately populated SPACEFINDER_MYSQL_<ALIAS> environment value; do not reuse the placeholder JSON unchanged. Do not put private endpoints or credentials in this repository.

- Toggle **ISO files in this folder** to show indexed .iso files in the current treemap folder and its descendants. It works with text, category, and Results filters; toggle it off to return to normal search. This does not scan, copy, or remove files.

## Recovery and tests

- python -m unittest discover -s native
- python -m unittest discover -s context
- python tools/scratch_restore.py native/spacefinder.py

Tests use temporary fixtures, not live drives or stores. See [disaster recovery](docs/disaster-recovery.md) and [source scope](docs/source-scope.md).
