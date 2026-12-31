"""Model Context Protocol support: serve chosen routes as agent tools with ``app.add_mcp()``."""

from .components import MCPPrompt, MCPResource
from .interact import Elicit, Progress, mcp_elicit, mcp_progress
from .oauth import MemoryOAuthStore, OAuthSignIn, SQLiteOAuthStore
from .server import MCPServer, MCPTool, fixed_token_auth

__all__ = [
    "Elicit",
    "MCPPrompt",
    "MCPResource",
    "MCPServer",
    "MCPTool",
    "MemoryOAuthStore",
    "OAuthSignIn",
    "Progress",
    "SQLiteOAuthStore",
    "fixed_token_auth",
    "mcp_elicit",
    "mcp_progress",
]
