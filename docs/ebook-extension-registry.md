# E-book review

Choose **E-book Review** above the treemap or **View → E-book review**. SpaceFinder reads the active SQLite scan in a read transaction, including the committed write-ahead log. Opening this view builds a private review beside the index in a folder ending in .books. It does not start a scan or open original documents. **View → Open saved review** opens an existing review database.

## Find and classify books

- **E-book candidates** includes EPUB, Kobo EPUB, Mobipocket, Kindle, FictionBook, Sony BBeB and Microsoft Reader formats. Registration uses the final suffix, ignoring case. A name ending in .epub.tmp is excluded.
- **PDF review** keeps ambiguous and unreadable PDFs available for a decision. Select a row, enter a reason and choose **Likely e-book**, **Not an e-book** or **Needs review**. An owner decision takes precedence.
- **Other formats to review** includes ambiguous extensions such as PDB, PRC, CHM and comic archives.
- **Verified reading shelf** includes unchanged entries matching a local shelf receipt and PDFs longer than 50 pages after page analysis. A page count alone does not establish the document type.

Use **Export selected** to save selected rows to a new CSV. The CSV includes private file paths. A review never moves, imports or deletes a document.

## Local analysis

**Refresh Analysis** reads PDF page counts from the indexed originals and saves a new review. It carries forward manual decisions when the indexed path, size and modified time still match. The page-count reader skips encrypted, oversized and unreadable files. A saved review configured for automatic refresh may run analysis when the completed index is newer.

**Let LLM Decide** processes one or two selected, unresolved PDFs. A matching same-folder book can supply a heuristic without a model call. With confirmation, the reader samples up to three pages, attempts local OCR for sparse text, and sends bounded evidence to Ollama on the same computer. **Admin / Compare Models** compares selected local models on one PDF or a chosen image. Model suggestions never modify the original files.

The desktop and Python archive look for the PDF libraries alongside their respective launcher. SPACEFINDER_PDF_LIBRARIES can optionally point to an absolute library directory. SPACEFINDER_TESSDATA can point to a directory with English OCR data. The local model tools use the loopback Ollama service on port 11434.
