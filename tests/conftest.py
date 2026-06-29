"""Make the repository root importable so ``import agent`` / ``import tools``
work whether pytest is invoked from the repo root or elsewhere.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
