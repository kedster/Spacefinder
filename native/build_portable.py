"""Build a portable Python archive or a standalone Windows executable."""
import argparse
import shutil
import subprocess
import sys
import zipapp
from pathlib import Path
from tempfile import TemporaryDirectory

MODULES = ("spacefinder", "features", "scan_core", "windows_disk", "reports", "commands",
           "desktop_tools", "scheduling", "searches", "file_operations")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", action="store_true", help="Build the Windows EXE with PyInstaller")
    parser.add_argument("--output-dir", type=Path, default=Path("dist"))
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    if args.exe:
        if sys.platform != "win32":
            parser.error("Build the Windows executable on Windows.")
        with TemporaryDirectory(prefix="spacefinder-build-") as work:
            subprocess.run([sys.executable, "-m", "PyInstaller", "--onefile", "--noconfirm", "--name", "Spacefinder",
                            "--distpath", str(output), "--workpath", work, "--specpath", work,
                            str(root / "spacefinder.py")], check=True)
        print(output / "Spacefinder.exe")
    else:
        archive = output / "Spacefinder.pyz"
        with TemporaryDirectory(prefix="spacefinder-source-") as temp:
            staging = Path(temp)
            for module in MODULES:
                shutil.copyfile(root / (module + ".py"), staging / (module + ".py"))
            (staging / "__main__.py").write_text("from spacefinder import main\nraise SystemExit(main())\n",
                                                encoding="utf-8")
            zipapp.create_archive(staging, archive, compressed=True)
        print(archive)


if __name__ == "__main__":
    main()
