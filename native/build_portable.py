"""Build a portable Python archive or a standalone Windows executable."""
import argparse
import shutil
import subprocess
import sys
import zipapp
from pathlib import Path
from tempfile import TemporaryDirectory

MODULES = ("spacefinder", "features", "scan_core", "session_store", "windows_disk", "reports", "commands",
           "desktop_tools", "scheduling", "searches", "file_operations", "ebook_review",
           "ebook_classify", "review_analysis", "pdf_page_metadata", "extension_registry",
           "media_library", "media_models", "media_move", "media_reindex", "review_panel",
           "enrichment", "av_enrichment", "book_enrichment", "visual_enrichment", "music_catalog", "music_art")
CONTEXT_MODULES = ("context_catalog", "context_cli", "context_sources", "context_sources_gui",
                   "context_documents", "context_document_engine", "context_media",
                   "context_office", "context_video_frames")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", action="store_true", help="Build the Windows EXE with PyInstaller")
    parser.add_argument("--output-dir", type=Path, default=Path("dist"))
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    context = (root.parent if root.name == "native" else root) / "context"
    modules = list(CONTEXT_MODULES)
    modules.extend(("index_bundle", "export_window", "source_preview", "query_receipts"))
    if (context / "transfer_registry.py").is_file() or (context / "evidence_transfer.py").is_file():
        modules.extend(("transfer_registry", "evidence_transfer"))
    for module in modules:
        if not (context / (module + ".py")).is_file():
            parser.error(f"Missing SpaceFinder source module: {module}")
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    if args.exe:
        if sys.platform != "win32":
            parser.error("Build the Windows executable on Windows.")
        with TemporaryDirectory(prefix="spacefinder-build-") as work:
            subprocess.run([sys.executable, "-m", "PyInstaller", "--onefile", "--noconfirm", "--name", "Spacefinder",
                            "--distpath", str(output), "--workpath", work, "--specpath", work,
                            "--paths", str(context), *("--hidden-import=" + name for name in modules),
                            str(root / "spacefinder.py")], check=True)
        print(output / "Spacefinder.exe")
    else:
        archive = output / "Spacefinder.pyz"
        with TemporaryDirectory(prefix="spacefinder-source-") as temp:
            staging = Path(temp)
            for module in MODULES:
                shutil.copyfile(root / (module + ".py"), staging / (module + ".py"))
            shutil.copyfile(root / "office_metadata.py", staging / "office_metadata.py")
            for module in modules:
                shutil.copyfile(context / (module + ".py"), staging / (module + ".py"))
            (staging / "__main__.py").write_text("from spacefinder import main\nraise SystemExit(main())\n",
                                                encoding="utf-8")
            zipapp.create_archive(staging, archive, compressed=True)
        print(archive)


if __name__ == "__main__":
    main()
