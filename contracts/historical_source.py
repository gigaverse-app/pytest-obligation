"""Load a contract's hash-pinned, pre-fix implementation for mutation replay."""

import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def load_snapshot(path: Path, sha256: str, bindings: Mapping[str, Any]) -> dict[str, Any]:
    source = path.read_bytes()
    assert hashlib.sha256(source).hexdigest() == sha256, f"{path} was edited"
    namespace = dict(bindings)
    exec(compile(source, str(path), "exec"), namespace)
    return namespace
