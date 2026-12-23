import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="labledger_test_")
os.environ["DB_PATH"] = str(Path(_TMP) / "session.db")
os.environ["ENABLE_SCHEDULER"] = "false"
os.environ["AUTO_SEED"] = "true"
os.environ.pop("LLM_API_KEY", None)
