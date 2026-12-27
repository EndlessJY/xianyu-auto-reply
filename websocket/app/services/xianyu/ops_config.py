"""Local operations runtime configuration loader (sanitized for public fork).

Reads optional private runtime configuration from ``<XIANYU_STATE_DIR>/ops_runtime_config.json``
(outside the git repository) or environment variables so sensitive shop prompts,
seller CDN image URLs, and alert targets never enter source control.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict

# Default OPS_ROOT resolves to the parent directory of the xianyu-auto-reply repo.
OPS_ROOT = Path(
    os.environ.get("XIANYU_OPS_ROOT")
    or Path(__file__).resolve().parents[5]
)
STATE_DIR = Path(
    os.environ.get("XIANYU_STATE_DIR")
    or (OPS_ROOT / "state")
)
OPS_RUNTIME_CONFIG_FILE = Path(
    os.environ.get("XIANYU_OPS_RUNTIME_CONFIG")
    or (STATE_DIR / "ops_runtime_config.json")
)


def load_ops_runtime_config() -> Dict[str, Any]:
    """Load optional private ops config JSON; return empty dict if absent or unreadable."""
    try:
        if OPS_RUNTIME_CONFIG_FILE.exists():
            data = json.loads(OPS_RUNTIME_CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}
