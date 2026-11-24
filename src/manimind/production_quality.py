"""Shared version and reading-unit primitives for local speech checks."""
from __future__ import annotations
import hashlib
import json
import re
from typing import Any

PRODUCTION_VERSION = 2
MAX_SCREEN_UNITS = 70
MAX_LABEL_UNITS = 26

def fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()



def text_units(text: str) -> int:
    """Layout units, not a linguistic quality score: CJK glyphs plus word tokens."""
    return len(re.findall(r"[\u3400-\u9fff]|[A-Za-z0-9]+", text))

