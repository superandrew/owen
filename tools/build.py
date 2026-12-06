#!/usr/bin/env python3
"""Build a standalone standard-library zip application, without docs, tests or lab data.

The default artifact is dist/owen, the primary Owen command."""
from pathlib import Path
import shutil
import sys
import tempfile
import zipapp

root = Path(__file__).resolve().parent.parent
target = Path(sys.argv[1] if len(sys.argv) > 1 else root / "dist/owen").resolve()
target.parent.mkdir(parents=True, exist_ok=True)
with tempfile.TemporaryDirectory() as temp:
    app = Path(temp)
    shutil.copytree(root / "llmdev", app / "llmdev", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (app / "__main__.py").write_text("from llmdev.cli import main\nraise SystemExit(main())\n")
    zipapp.create_archive(app, target, interpreter="/usr/bin/env python3", compressed=True)
target.chmod(0o755)
print(target)
