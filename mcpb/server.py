"""Punto de entrada de la extensión .mcpb: Claude Desktop lo ejecuta con `uv run`."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from bc_scraper.mcp_server import main  # noqa: E402

main([])
