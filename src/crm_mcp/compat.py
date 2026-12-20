"""Cross-platform entrypoint helpers.

CIRM runs on macOS, Linux and Windows (native or container). These helpers
keep console/stdio behaviour identical across the three.
"""
from __future__ import annotations

import sys


def ensure_utf8_stdio(errors: str = "replace") -> None:
    """Force UTF-8 on stdout/stderr.

    On Windows, redirected output defaults to a locale encoding (cp1252,
    cp936, ...): every em-dash or non-ASCII name would either crash the CLI
    with UnicodeEncodeError or, on the stdio MCP transport, corrupt the
    JSON-RPC stream, which must be UTF-8. Reconfiguring is a no-op when the
    stream is already UTF-8 or is not a TextIOWrapper (pytest capture, IDEs).
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors=errors)
        except (ValueError, OSError):  # detached, closed or non-reconfigurable
            pass
