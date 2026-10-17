"""Synthetic idle worker for Windows launcher cancellation; no network or database."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.common.parent_watch import watch_parent

watch_parent()
probe = Path(sys.argv[1])
probe.write_text(str(os.getpid()), 'utf-8')
deadline = time.monotonic() + 20
while time.monotonic() < deadline and not probe.with_suffix('.stop').exists():
    time.sleep(.05)
