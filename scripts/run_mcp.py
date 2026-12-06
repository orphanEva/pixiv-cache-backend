"""On-demand stdio adapter inside the unified backend container.

Never send diagnostic messages to stdout: it is the MCP JSON-RPC stream.
"""
import os

from app.mcp.__main__ import main


if __name__ == "__main__":
    os.environ.setdefault("PIXIV_MCP_BACKEND_URL", "http://127.0.0.1:8000")
    os.environ.setdefault("PIXIV_MCP_API_KEY", os.getenv("API_KEY", ""))
    main()
