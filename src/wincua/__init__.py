"""wincua — fast, reliable Windows Computer-Use MCP server."""

from .win32 import ensure_dpi_awareness

ensure_dpi_awareness()

__all__ = ["ensure_dpi_awareness"]
