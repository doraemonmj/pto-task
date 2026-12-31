"""Resolve source files for individual unittest runs and isolated test copies."""
from pathlib import Path
import sys

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"

# Match the imports used by the installed entry points without exporting a
# PYTHONPATH to queue jobs or relying on the caller's working directory.
sys.path.insert(0, str(SRC))
