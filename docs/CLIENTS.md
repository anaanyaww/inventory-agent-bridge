# Connecting an MCP client

The connector is a standard MCP server over **stdio**. Any MCP client that can launch a local
command can use it: desktop chat apps, IDE assistants and CLI agents. No secret goes into the
client config. The server reads tokens from the OS keychain and the client id and secret from the
repo's `.env`.

## Prerequisites

```bash
uv sync
uv run iab auth login     # one-time browser consent; tokens go to the OS keychain
uv run iab auth status    # selects the organization; costs 1 API call
```

## Client configuration

Most clients take a JSON block like this (the key is usually `mcpServers`). Use absolute
paths: GUI apps don't inherit your shell's `PATH`.

```json
{
  "mcpServers": {
    "zoho-inventory": {
      "command": "/absolute/path/to/uv",
      "args": [
        "--directory", "/absolute/path/to/inventory-agent-bridge",
        "run", "--quiet", "iab", "serve", "--toolset", "read"
      ]
    }
  }
}
```

`which uv` prints the path to `uv`. Restart the client after editing its config.

CLI agents that manage servers from the command line usually accept the same command after `--`:

```bash
<client> mcp add zoho-inventory -- "$(which uv)" --directory "$PWD" run --quiet iab serve --toolset read
```

## Toolsets

| Flag | Tools | Use when |
|---|---|---|
| `--toolset read` (default) | 8 read-only tools | Q&A, reporting, any unattended use |
| `--toolset all` | adds the guarded write tools | a human is available to approve changes in a terminal |

## Verify

```bash
uv run python scripts/smoke.py   # launches the server over stdio, calls every read tool (~11 API calls)
```

Server logs are JSON lines on **stderr**, one `tool_call` line per call, with duration, Zoho
calls and remaining quota. They never go to stdout, which carries the MCP protocol.
