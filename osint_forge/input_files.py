"""Read files and JSON a person gave on the command line, and say in one line why they cannot be used."""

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
    return parse_json(read_text(path, error), str(path), error)


def parse_json(text: str, name: str, error: type[Exception]) -> Any:
    """``name`` tells the reader which text is meant."""
    try:
        value = json.loads(text)
        if "\\ud" in text.lower():
            json.dumps(value, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError as exc:
        raise error(f"{name} holds half a character (an unpaired surrogate), which cannot be saved") from exc
    except ValueError as exc:
        raise error(f"{name} is not valid JSON: {exc}") from exc
    return value
