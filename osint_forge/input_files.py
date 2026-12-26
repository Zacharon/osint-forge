"""Read files a person named on the command line, and say in one line why one cannot be used."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def read_text(path: str | Path, error: type[Exception]) -> str:
    """Raise ``error`` when the file is missing, cannot be opened or is not UTF-8 text."""
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise error(f"cannot read {path}: {exc.strerror or exc}") from exc
    except UnicodeDecodeError as exc:
        raise error(f"cannot read {path}: it is not UTF-8 text") from exc


def read_json(path: str | Path, error: type[Exception]) -> Any:
    """Like ``read_text``, and also raise ``error`` when the text is not JSON."""
    text = read_text(path, error)
    try:
        return json.loads(text)
    except ValueError as exc:
        raise error(f"{path} is not valid JSON: {exc}") from exc
