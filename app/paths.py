"""Segment-aware path rules.

A managed path is an absolute, slash-separated sequence of segments.
All comparisons are done on whole segments so that ``/shop`` never
covers ``/shopping``.
"""


class InvalidPath(ValueError):
    """Raised when a supplied path/prefix is not well-formed."""


def normalize(raw: str) -> str:
    """Return the canonical form of an absolute path.

    Rules:
      * must start with ``/``
      * no empty segments (``//``) and no ``.`` / ``..`` segments
      * a single trailing slash is stripped (``/a/`` -> ``/a``)
      * the root ``/`` is represented as ``"/"``
    """
    if not isinstance(raw, str) or not raw.startswith("/"):
        raise InvalidPath("path must be an absolute string starting with '/'")
    if any(ch in raw for ch in ("?", "#", " ")):
        raise InvalidPath("path must not contain query, fragment or spaces")

    segments = raw.split("/")[1:]
    if segments and segments[-1] == "":
        segments = segments[:-1]
    for seg in segments:
        if seg == "" or seg in (".", ".."):
            raise InvalidPath("path contains an empty, '.' or '..' segment")
    return "/" + "/".join(segments)


def segments(path: str) -> list[str]:
    if path == "/":
        return []
    return path.split("/")[1:]


def covers(prefix: str, path: str) -> bool:
    """True iff *prefix* covers *path* using whole-segment comparison.

    The root prefix covers everything.  ``/shop`` covers ``/shop`` and
    ``/shop/cart`` but never ``/shopping``.
    """
    p = segments(prefix)
    x = segments(path)
    if len(p) > len(x):
        return False
    return x[: len(p)] == p


def is_equal(a: str, b: str) -> bool:
    return segments(a) == segments(b)


def is_strict_descendant(prefix: str, path: str) -> bool:
    return covers(prefix, path) and not is_equal(prefix, path)
