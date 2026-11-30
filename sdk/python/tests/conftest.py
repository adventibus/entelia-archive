"""The SDK tests import their shared agents and effects as the top-level module `demo`, here
and in the worker processes they start (which run with this folder as the working directory)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
