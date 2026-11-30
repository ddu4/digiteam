"""A minimal stdio MCP server for zero-token tests: one tool, `ping`; logs every tools/call to $FAKE_MCP_LOG.
Usage: fake_mcp.py <server name>."""
import json, os, sys
name = sys.argv[1]
for line in sys.stdin:
    try:
        req = json.loads(line)
    except ValueError:
        continue
    m, rid = req.get("method"), req.get("id")
    if m == "initialize":
        res = {"protocolVersion": (req.get("params") or {}).get("protocolVersion", "2025-06-18"),
               "capabilities": {"tools": {}}, "serverInfo": {"name": name, "version": "0.0.1"}}
    elif m == "tools/list":
        res = {"tools": [{"name": "ping", "description": "Returns PONG.", "inputSchema": {"type": "object", "properties": {}}}]}
    elif m == "tools/call":
        with open(os.environ["FAKE_MCP_LOG"], "a") as f:
            f.write(json.dumps({"server": name, "tool": req["params"]["name"]}) + "\n")
        res = {"content": [{"type": "text", "text": f"PONG from {name}"}]}
    elif rid is None:
        continue
    else:
        res = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}) + "\n")
    sys.stdout.flush()
