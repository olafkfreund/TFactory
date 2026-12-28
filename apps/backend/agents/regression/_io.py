"""Shared atomic JSON persistence for the regression agent stores."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from core.file_utils import atomic_write


def write_json(path: Path, data: dict[str, Any]) -> None:
    """Persist *data* as indented JSON atomically (write-temp-then-rename)."""
    with atomic_write(path, perms=0o666) as f:
        f.write(json.dumps(data, indent=2, sort_keys=True))
