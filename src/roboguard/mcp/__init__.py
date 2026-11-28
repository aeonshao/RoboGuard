"""RoboGuard MCP and External MCP servers (architecture: "MCP tools and permissions").

permissions.py  the single role/tool/view table
credentials.py  per-task token issuing and server-side authorization
internal.py     RoboGuard MCP: case evidence and deterministic tools
external.py     External MCP: authoritative-source lookup (replay backend)
app.py          one ASGI process serving both
"""
