"""Model Context Protocol support: serve chosen routes as agent tools with ``app.add_mcp()``."""

from .server import MCPServer, MCPTool

__all__ = ["MCPServer", "MCPTool"]
