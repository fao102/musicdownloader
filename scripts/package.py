#!/usr/bin/env python3
"""Build the downloadable app: one zip that runs on Windows, Mac and Linux.

    npm --prefix frontend run build      # first, so frontend/dist exists
    python scripts/package.py            # -> release/Drop-and-Download.zip

The zip holds the app's tracked files (no tests or CI config) plus the built frontend.
People unzip it and double-click start-windows.bat / start-mac.command, or run ./start-linux.sh.
"""
from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAME = "Drop-and-Download"
SKIP = ("tests/", ".github/", "scripts/", "docs/", "pytest.ini", "requirements-dev.txt", ".gitignore")
EXECUTABLE = {"start-mac.command", "start-linux.sh"}


def files() -> list[Path]:
    tracked = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    built = [p.relative_to(ROOT).as_posix() for p in (ROOT / "frontend" / "dist").rglob("*") if p.is_file()]
    if not built:
        sys.exit("frontend/dist is empty: run  npm --prefix frontend run build  first.")
    return sorted(Path(f) for f in {*tracked, *built} if not f.startswith(SKIP))


def main() -> None:
    out = ROOT / "release" / f"{NAME}.zip"
    out.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel in files():
            info = zipfile.ZipInfo.from_file(ROOT / rel, f"{NAME}/{rel.as_posix()}")
            mode = 0o755 if rel.name in EXECUTABLE else 0o644      # launchers stay double-clickable
            info.external_attr = (0o100000 | mode) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, (ROOT / rel).read_bytes())
    print(f"Wrote {out.relative_to(ROOT)} ({out.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
