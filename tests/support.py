"""Load domain modules without executing Home Assistant's integration entry point."""

from pathlib import Path
import sys
import types

ROOT = Path(__file__).resolve().parents[1]
package = types.ModuleType("hems")
package.__path__ = [str(ROOT)]
sys.modules.setdefault("hems", package)
