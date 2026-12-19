"""Model Context Protocol support: serve chosen routes as agent tools with ``app.add_mcp()``."""

from .components import MCPPrompt, MCPResource
from .server import MCPServer, MCPTool, fixed_token_auth

__all__ = ["MCPPrompt", "MCPResource", "MCPServer", "MCPTool", "fixed_token_auth"]
