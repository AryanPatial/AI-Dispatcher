import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "aws"))
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")


@pytest.fixture
def tiny():
    """Depot + 3 houses, 10 minutes apart everywhere."""
    ids = ["DEPOT", "A", "B", "C"]
    return {"ids": ids, "minutes": [[0 if i == j else 10 for j in range(4)] for i in range(4)]}


def job(jid, loc, jtype="drain_clog", priority="normal", ws="08:00", we="17:00"):
    return {"job_id": jid, "loc_id": loc, "job_type": jtype, "priority": priority, "window_start": ws, "window_end": we}
