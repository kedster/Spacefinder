# E-book extension registry (v1)

This is the first, metadata-only discovery pass. The classifier reads the completed native SQLite index, not original files. Use an explicit private path that does not yet exist for its output:

    python native/extension_registry.py PATH_TO_COMPLETED_STOCK_INDEX PATH_TO_PRIVATE_REVIEW_DB

The app does not move, copy, open, import, render or send discovered originals. A missing source file may still appear until its stock index is refreshed. The output contains local paths and is private, even though it contains no file contents.

- ebook_candidates shows dedicated formats: EPUB, Kobo EPUB, Mobipocket, Kindle AZW/AZW3/AZW4/KFX, FictionBook, Sony BBeB and Microsoft Reader. A result is a format candidate, not a verified readable book.
- shared_format_review covers ambiguous containers and formats. PDB is not an e-book by extension; it can be a debugger symbol file. PRC, CHM, DjVu and comic archives are review-only.
- pdf_review lists every indexed PDF as needs_review and explains that content has not been evaluated. A book, receipt, encrypted file or unreadable PDF cannot be promoted by suffix.
- extension_registry holds the versioned broad type, format, route and reason. Additional ordinary document/media categories route to other; unmapped and temporary suffixes fall back to unsupported. Matching is case-insensitive and uses the final suffix, so a file ending in .epub.tmp is not an EPUB.
- owner_decisions is separate and initially empty. This pass does not record human decisions, classify PDF content, provide a desktop panel, or authorize migration.
- scan_receipt gives the source scan time, scope, unreadable-entry count and skipped-link count. Do not read omitted or inaccessible locations as empty.

Examples: a read-only SQLite viewer can filter ebook_candidates by filename or extension. The native search remains available for ordinary source lookups. For future runs create a new private review file; never overwrite a prior review DB.

Synthetic fixture coverage includes mixed-case EPUB, Kindle formats, a fake EPUB suffix, a debug-symbol collision, PDF placeholder rows representing a book/receipt/ambiguous document, native search, and the absence of any automatic owner decision. These filename fixtures validate routing, not format parsers or PDF semantics. Expand the registry only with documented or fixture-backed rules, and bump the version when an existing route changes.

## Review screen

In the updated native app, choose **E-book Review** and open a review database created using the current extension registry above. You can also run:

    python native/ebook_review.py PATH_TO_PRIVATE_REVIEW_DB

The screen shows scan time, unreadable entries, counts by route, literal filename filtering, and bounded paging. Select a PDF or ambiguous format, enter a short reason, and save a manual decision. Manual decisions do not change the candidate classification or original scan. PDF rows stay in review until a reviewer acts; this slice performs no migration or Calibre import. A format candidate is not proof that the book opens.

## Local, opt-in PDF review

Select one or two unresolved PDFs in **PDF review**, then choose **Let LLM
Decide**. Manually decided rows are not sent. An existing same-folder,
dedicated e-book candidate with the same normalized title and unchanged
size/mtime provides a heuristic result, not proof of readable content or
authorization to migrate; the matcher does not open the source. A human
decision always wins. Only a separate additive table in the existing
private review SQLite file stores model, heuristic and metadata results;
the original scan and files are untouched. PDF text and raw model replies
are not written into the review database.

On explicit confirmation, local extraction checks the PDF remains inside
an approved scan root and agrees with the scan. It samples no more than
three pages (first, second, middle, deduplicated), limits evidence to
1,500 characters per page, and uses local English OCR at 140 DPI only
when native text is sparse and the page-size bound allows it. PDFs over
100 MB, malformed or changed files, and unusable extraction are flagged.
Extraction has a 50-second bound; each local model request is limited to
75 seconds and 380 generated tokens. A structurally invalid or unsupported
Mistral verdict may be tried once with Gemma, without changing the evidence.
Missing citations or conflicting classifications never become definitive
results. Do not use this as unattended migration approval.

**Admin / Compare Models** uses one selected PDF, or a manually chosen
PNG/JPEG/WebP no larger than 8 MB. Choose eligible installed local models;
the tool sends the same bounded input to each one sequentially on loopback,
shows each returned output, status and timing, and saves no decision.
Image mode requires a vision model. ZIP internals and container inspection
are not covered. This is a local source preview; no packaged deployment,
reindex, transcript upload, or file migration is included.

The opt-in synthetic smoke tool uses local Ollama and the approved PDF
toolkit to check the hidden Tk entry point and fixture files only. Set
PYTHONPATH to native plus the toolkit's py directory, then run
python tools/smoke_ebook_review.py.
## Next iteration: reading shelf policy (staged, not wired to migration)

**E-book** means the collection kept for reading, not a document type. Keep the
actual kind (report, manual, guide, invoice, etc.) and its evidence separate.
For PDFs, the shelf rule has this precedence:

1. An exact owner rejection for the current indexed item wins. A similar title
   or a negative model guess is not an owner rejection.
2. A positively identified invoice, receipt or transactional form stays in
   the categorized PDF view, at any page count.
3. Verified books, manuals and guides may qualify under the page threshold.
   Otherwise an actual page count greater than 50 qualifies, including reports.
   Exactly 50 is not enough by itself; unknown is not evidence of length.
4. Every PDF remains findable by document category (including Unresolved) and
   by normal index lookup, whether or not it qualifies for the reading shelf.

Keep original names, locations and evidence. The future right-click **Remove
from reading shelf** action should preview and record the original path,
current shelf path, indexed return destination and decision/reason before
moving anything. Default to logical removal, not deleting the original. If a
physical return is needed, check the destination, do not overwrite, verify
the destination copy before removing the shelf copy, update only affected
index entries and preserve an undo receipt. Allow owners to correct the kind
or shelf decision; do not let a background run undo that choice. Verify both
normal PDF lookup and shelf lookup after a change, then reindex only impacted
paths when the file moved. Never drop ambiguous or short PDFs from search.
This action, database wiring and physical moves are not implemented here.

## Verified receipt and deterministic first pass

A private reading-shelf-verified.json beside the new review DB can carry
version 1 migration receipts. A PDF matches only if the normalized absolute
destination, indexed size and timestamp, and current regular-file size and
nanosecond timestamp agree; a valid SHA-256 must be present in the receipt
from the verified move, but this pass does not rehash files. Conflicting
duplicate entries or changed files do not get receipt promotion. Old source
paths in a move log are not aliases for the destination.

New projections automatically try only local PyMuPDF page metadata, no OCR
or model, for up to 1,000 unresolved PDFs no larger than 100 MB in a
30-second subprocess. Use --pdf-libraries or SPACEFINDER_PDF_LIBRARIES for
an existing local toolkit. Missing, repaired, encrypted or unreadable
material stays in PDF review unless it has a valid verified receipt or an
owner decision. At the cap, remaining files stay visible in PDF review.
Use --previous-review for read-only reuse of exact unchanged owner decisions
and successful page counts; the review DB is never overwritten. The verified
shelf is visible in a separate view. Owner rejection or request for further
review overrides the automatic shelf, and such files stay in searchable PDF
review. Short manual/guide status still requires explicit evidence (this pass
does not infer it from filenames). Reproject after destination changes.

In the local preview, choose **Refresh Analysis** and select a completed
SpaceFinder stock database once. The preview remembers the approved input
and last private projection beside the review DB. Future refreshes need no
picker or CLI flags. When opening the preview, a newer completed stock
database triggers a background refresh from that same approved input. The
prior review stays available if refresh fails. This does not schedule a
file scan, modify the stock DB, call a model, or move originals.

Optional PDF tools use the installed Python packages. For a separately installed toolkit, set `SPACEFINDER_PDF_LIBRARIES` to its absolute package directory and `SPACEFINDER_TESSDATA` to the optional OCR data directory before launching SpaceFinder. Without a usable parser, unresolved PDFs stay in review.
