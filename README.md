# SpaceFinder

SpaceFinder indexes selected folders in SQLite for local file search, disk usage reports and a desktop treemap. The optional Context Sources tools keep a separate catalog for metadata and exports. Neither requires a running graph service.

[Version 1.0.1](VERSION) checks for conflicting inventory records before a refresh replaces the last complete inventory. See the [upgrade notes](CHANGELOG.md) if you already have a catalog.

## Run the desktop app

Run the examples from the repository root. The output below was captured in PowerShell on Windows with Python 3.10.10. The native entry point imports Tkinter, including for CLI commands.

```powershell
python native/spacefinder.py
```

This opened the Spacefinder window and exited with code 0 when closed. It produced no terminal output. The launch check used a temporary user profile.

Select **Targets** before **Scan / Rescan**. Choose **ISO** and any other file types to include their combined results in the current folder and its descendants. Toggle them off to clear the selection without rescanning.

## Desktop review and export

- **E-book Review** opens the current index. **View → Open saved review** opens a separate review database. See [PDF analysis and local model settings](docs/ebook-extension-registry.md).
- **Reports → Document metadata** inspects selected Office and OpenDocument packages. Save an unmapped-field review queue or export local RDF. Suggestions from local Ollama stay separate from verified mappings.
- **Sources → Export and replay** lists the current index and its enrolled Context sources. **Add index** includes another completed index. Choose rows and fields, then **Export full**. The destination contains private JSON Lines files and a local tracking database. **Export changes** uses the same destination, sources and fields. Keep the tracking database with the producer.
- **Replay file** builds a separate replayed.sqlite beside the chosen file. Apply the full file before its changes in order. A copied bundle can be replayed under its original filename. Only open files from a trusted sender. A matching digest establishes file integrity alone.

The local multi-index format is `spacefinder-local-bundle/1`. It includes all eligible values for the chosen fields and sources, including the selected columns of a relational view when enabled. Changes require proven record continuity. An older index without file identities can export a full snapshot immediately. After a new scan establishes identity records, start a new full export before using changes.

The default native index is `~/.spacefinder/index.db`. Display preferences and saved searches live beside it in `<index>.settings.json` and `<index>.searches.db`. The thumbnail cache stays in `~/.spacefinder/thumbs` even in portable mode. Keep indexes, exports and credentials outside the checkout.

## Command-line tools

Use `--db` with a subcommand. Supplying only `--db` and a path does not open the desktop app. Use separate database files for the native index and the context catalog.

<details>
<summary>Native scans, reports, snapshots and scheduling</summary>

```powershell
python native/spacefinder.py --help
```

```text
usage: spacefinder.py [-h] [--db FILE] [--portable] [--admin]
                      {scan,watch,report,export,snapshot,compare,schedule} ...

Spacefinder disk usage analysis

positional arguments:
  {scan,watch,report,export,snapshot,compare,schedule}
    scan                Index drives or folders
    watch               Run repeated scans and print the changes
    report              Write a report from the current index
    export              Export indexed files as CSV, HTML or XML
    snapshot            Save a named SQLite snapshot
    compare             Compare two snapshots or a snapshot and the current
                        index
    schedule            Manage recurring Windows Task Scheduler scans

options:
  -h, --help            show this help message and exit
  --db FILE             Path to the scan index
  --portable            Store the index alongside Spacefinder
  --admin               Relaunch with Windows administrator permissions
```

</details>

<details>
<summary>Context catalog, search and local RDF export</summary>

```powershell
python context/context_cli.py --help
```

```text
usage: context_cli.py [-h] --db DB
                      {scan,search,export-rdf,exclude,restore,correct} ...

positional arguments:
  {scan,search,export-rdf,exclude,restore,correct}

options:
  -h, --help            show this help message and exit
  --db DB
```

</details>

<details>
<summary>Source enrollment, refresh and status</summary>

```powershell
python context/context_sources.py --help
```

```text
usage: context_sources.py [-h] --db DB
                          {add,list,refresh-all,show,refresh,pause,resume,remove,search,export-rdf}
                          ...

SpaceFinder's independently refreshed, explicitly enrolled context sources.

positional arguments:
  {add,list,refresh-all,show,refresh,pause,resume,remove,search,export-rdf}

options:
  -h, --help            show this help message and exit
  --db DB               private local context catalog, not the disk-usage DB
```

</details>

## Share reviewed inventory names

**Enrollment alone grants no export permission.** The existing `export-rdf` command writes active catalog observations, which can include private paths and values. For the [V1 contract](docs/contracts/spacefinder-evidence-transfer.v1.md), select one metadata-only Context folder in **Sources → Export and replay → Name-only V1**. Review the names, recipient, purpose and duration. The [Name-only producer](context/evidence_transfer.py) writes JSON Lines beside the catalog and never sends the file to a receiver.

1. Use a completed, current Context Sources folder inventory with body extraction off. Older catalogs need a successful authorized refresh to record coverage and identities.
2. Call [`reviewable`](context/transfer_registry.py) and choose the exact record IDs and names the owner approves. `approve` binds that selection to the source, recipient, purpose and expiry. A renamed record with proven continuity needs `confirm_changes`. Additional records need a new grant.
3. Call `publish` with the private catalog path, scope, recipient and purpose. It reads the index without opening the original files. `verify` checks the current artifact against the active grant and inventory. `revoke` invalidates the scope. Previously written files remain on disk.

Each file must have exactly one inventory `Name` matching its recorded identity and one `Extraction status` of `inventory_only`. A missing, partial or conflicting observation rolls back the refresh. The source reports `error` if it has never refreshed successfully. Otherwise it reports `stale` and keeps the last complete inventory.

The producer checks stored inventories too. If an older catalog contains conflicting observations, `publish` and `verify` return `unavailable` even when the counts match. Complete an authorized refresh before retrying. A failed refresh leaves existing export files untouched.

The producer stores `evidence-<snapshotId>.jsonl` beside the catalog. Use a private directory that supports hard links and a SQLite rollback journal. The producer rejects WAL mode. The `inventory-name-v1` profile writes up to 100 events per page and 1,000 pages per full snapshot, followed by a completion manifest. Repeating an identical request checks the existing file. A later complete refresh gets a new snapshot ID.

| Result | Meaning |
| --- | --- |
| `ready` | The completed snapshot contains approved, observed inventory names. |
| `empty` | Coverage is complete and no eligible names remain. The file contains only the manifest. |
| `unavailable` | Approval, coverage or publication could not be verified. Do not infer deletions or an empty source. |

<details>
<summary>Run a temporary example that approves one of two names, verifies the file and revokes the grant</summary>

```powershell
@'
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, "context")
from context_sources import Sources
from transfer_registry import reviewable, approve, revoke
from evidence_transfer import publish, verify

with TemporaryDirectory() as tmp:
    root = Path(tmp) / "input"
    root.mkdir()
    (root / "Reviewed.txt").touch()
    (root / "Private.txt").touch()
    index = Path(tmp) / "context.sqlite"
    request = {"recipient": "demo", "purpose": "review"}
    with closing(Sources(index)) as sources:
        sources.register("sample", "folder", root, body=False)
        print(sources.refresh("sample")["state"])
        generation, names = reviewable(sources.db, "sample")
        chosen = {k: v for k, v in names.items() if v == "Reviewed.txt"}
        scope = approve(sources.db, "sample", generation, chosen,
                        expires=datetime.now(timezone.utc) + timedelta(minutes=5),
                        **request)
        result = publish(index, scope, **request)
        print(result["state"], result["eventCount"])
        print("Verified:", verify(index, scope, **request) == result)
        revoke(sources.db, scope)
        print(verify(index, scope, **request)["kind"])
'@ | python -
```

```text
current
ready 1
Verified: True
unavailable
```

</details>

## Environment variables

The desktop app and the temporary example need no SpaceFinder-specific variables. The following settings apply to optional Context Sources features.

| Name | Purpose | Default when unset | Required? |
| --- | --- | --- | --- |
| `SPACEFINDER_MYSQL_<ALIAS>` | JSON connection settings for an enrolled MySQL view. Use the [example shape](config/context-mysql.example.json) with private values. | No connection settings. The driver uses port 3306 if omitted. | Only for refresh of that MySQL alias |
| `SPACEFINDER_FFPROBE` | Absolute local path to the context video metadata probe, named `ffprobe.exe` on Windows or `ffprobe` elsewhere. | Searches absolute local `PATH` entries, excluding the current directory. | No, if the probe is discoverable |
| `SPACEFINDER_TESSDATA` | Directory containing `eng.traineddata` for PDF pages and images embedded in Word documents. | `context/tessdata` beside the engine | No, if the data is in the default directory |
| `SPACEFINDER_PDF_LIBRARIES` | Absolute directory for e-book PDF reader libraries | The launcher's adjacent reader directory or Python environment | No |

MySQL aliases begin with an uppercase letter and allow up to 40 uppercase letters, digits or underscores. The JSON requires `host`, `database`, `user` and `password`. The `port` and `ssl_ca` keys are optional. Use a read-only account with access to the selected view.

An invalid `SPACEFINDER_FFPROBE` path stops probe discovery. Unset it to use `PATH`.

### System variables

| Name | Purpose | Default when unset | Required? |
| --- | --- | --- | --- |
| `PATH` | Native discovery of `ffmpeg` and `ffprobe`, and fallback discovery for context video metadata. | Native tools use Python's executable search. The context probe has no search entries if unset. | Only for tools that need discovery |
| `USERPROFILE` | Windows home directory for the default index and thumbnail cache. | Python falls back to `HOMEDRIVE` and `HOMEPATH`. | No, with a valid fallback |
| `HOMEDRIVE`, `HOMEPATH` | Windows home drive and path when `USERPROFILE` is absent. | An absent drive contributes an empty prefix. Without a home path, Python leaves `~` unresolved. | Only as the home fallback |
| `HOME` | Home directory for the default index and thumbnail cache on Unix. | Python looks up the account's home directory. | No, with a valid account entry |
| `LOGNAME`, `USER`, `LNAME`, `USERNAME` | Python checks these in order to identify the user creating a scheduled task. | First nonempty value. SpaceFinder supplies no username fallback. | A resolvable account is required for task creation |
| `USERDOMAIN` | Qualifies the Windows account used for scheduled scans. | Unqualified current username | No |
| `ProgramFiles`, `ProgramFiles(x86)`, `ProgramW6432` | Candidate parent directories for the Windows **Uninstall remnants** report. | Each missing directory is omitted. | No |

Pillow supports image analysis. The PDF and Word adapter imports PyMuPDF and pypdf. Binary XLS extraction uses xlrd, and MySQL refresh uses mysql-connector-python. The separate video frame OCR tool requires explicit FFmpeg, ffprobe and tessdata paths.

## Tests and recovery

The suites use temporary fixtures. Three image tests skipped in this run because Pillow was unavailable to the selected interpreter. Timing varies by machine.

```powershell
python -m unittest discover -s native
```

```text
.......................................
----------------------------------------------------------------------
Ran 39 tests in 1.777s

OK
```

```powershell
python -m unittest discover -s context
```

```text
.........sss..................................
----------------------------------------------------------------------
Ran 46 tests in 2.194s

OK (skipped=3)
```

<details>
<summary>Restore a synthetic native SQLite snapshot and compare the original and restored queries</summary>

```powershell
python tools/scratch_restore.py native/spacefinder.py
```

```json
{
  "fixture_only": true,
  "timings_ms": {
    "scan": 222,
    "backup": 227,
    "restore_and_integrity": 5,
    "original_query": 194,
    "restored_query": 257
  },
  "rows_matched": 1,
  "query_equal": true,
  "source_sha256_unchanged": true,
  "graph_restore": "untested: no release-bound graph adapter"
}
```

</details>

The recovery drill covers the native index. The [V1 tests](context/test_evidence_transfer.py) verify full snapshots. The [local bundle tests](context/test_index_bundle.py) compare incremental replay with a clean rebuild. These checks do not establish live source coverage or freshness.

See [disaster recovery](docs/disaster-recovery.md) and [source scope](docs/source-scope.md).
