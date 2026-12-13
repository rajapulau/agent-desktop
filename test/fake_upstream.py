"""Tiny Streamable HTTP MCP server standing in for Playwright MCP in bridge tests."""
import sys
from mcp.server.fastmcp import FastMCP

app = FastMCP("fake-upstream", host="127.0.0.1", port=int(sys.argv[1]))


@app.tool()
def echo(text: str) -> str:
    """Echo text back."""
    return "echo:" + text


app.run(transport="streamable-http")
