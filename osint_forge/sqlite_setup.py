"""One rule for every store: a database that ends up unused is closed again."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, suppress
from typing import Any


@contextmanager
def close_on_error(database: Any) -> Iterator[None]:
    """Close a connection or store when the block fails. Otherwise Windows keeps the file locked until Python cleans up."""
    try:
        yield
    except BaseException:
        with suppress(Exception):  # the first error says what went wrong
            database.close()
        raise
