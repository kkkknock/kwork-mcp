"""Human-like Kwork autopilot: read-only project scan, filtering, scoring and reply drafts.

The package never talks to Kwork for writes. Real offers are sent only by the MCP server
through ``prepare_write`` / ``commit_write`` after the user confirms the exact text,
price and recipient. Everything here is local: SQLite state, config and drafts.
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
