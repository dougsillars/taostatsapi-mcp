# taostats-mcp

MCP server for the [Taostats API](https://taostats.io). Exposes all Taostats API endpoints as MCP tools, dynamically generated from the `taostats.json` OpenAPI spec.

## Setup

### Install dependencies

```bash
pip install -e .
```

Or install directly:

```bash
pip install "mcp[cli]" httpx
```

### Set your API key

Get an API key from [taostats.io](https://taostats.io) and add it to a `.env` file in the project directory:

```bash
cp .env.example .env
# then edit .env with your key
```

### Run the server

```bash
python server.py
```

Or via the installed entry point:

```bash
taostats-mcp
```

## Claude Code Configuration

Add the following to your project `.mcp.json` (or `~/.mcp.json` for global access):

```json
{
  "mcpServers": {
    "taostats": {
      "command": "python",
      "args": ["/path/to/taostatsapi-mcp/server.py"]
    }
  }
}
```

## OpenClaw Configuration

Add the following to your `~/.openclaw/openclaw.json`:

```json
{
  "plugins": {
    "entries": {
      "mcp-adapter": {
        "enabled": true,
        "config": {
          "servers": [
            {
              "name": "taostats",
              "transport": "stdio",
              "command": "python",
              "args": ["/path/to/taostatsapi-mcp/server.py"]
            }
          ]
        }
      }
    }
  }
}
```

Then restart the gateway:

```bash
openclaw gateway restart
```

Make sure `mcp-adapter` is in your sandbox tool allowlist so agents can access the Taostats tools.

## Updating the API

To update the available tools, replace `taostats.json` with the latest OpenAPI spec from Taostats. No code changes needed — the server parses the spec at startup.
