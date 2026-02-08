"""Taostats API MCP Server.

Dynamically registers one MCP tool per Taostats API endpoint by parsing
the taostats.json OpenAPI spec at startup.
"""

import json
import os
import re
import sys
from pathlib import Path

import httpx
from dotenv import load_dotenv
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
BASE_URL = "https://api.taostats.io"
SPEC_FILE = Path(__file__).parent / "taostats.json"
WEBSOCKET_PATH = "/api/v1/rpc/ws/{target}"

# ---------------------------------------------------------------------------
# Spec parsing helpers
# ---------------------------------------------------------------------------


def _load_spec() -> dict:
    with open(SPEC_FILE, "r") as f:
        return json.load(f)


def _resolve_ref(spec: dict, ref: str) -> dict:
    """Resolve a $ref like '#/components/schemas/Foo' to its definition."""
    parts = ref.lstrip("#/").split("/")
    node = spec
    for part in parts:
        node = node[part]
    return node


def _resolve_schema(spec: dict, schema: dict) -> dict:
    """Recursively resolve $ref in a schema, inlining enums."""
    if "$ref" in schema:
        resolved = _resolve_ref(spec, schema["$ref"])
        return _resolve_schema(spec, resolved)
    result = {}
    for key, value in schema.items():
        if key == "properties" and isinstance(value, dict):
            result["properties"] = {
                k: _resolve_schema(spec, v) for k, v in value.items()
            }
        elif key == "items" and isinstance(value, dict):
            result["items"] = _resolve_schema(spec, value)
        elif isinstance(value, dict) and "$ref" in value:
            result[key] = _resolve_schema(spec, value)
        else:
            result[key] = value
    return result


# ---------------------------------------------------------------------------
# Tool name generation
# ---------------------------------------------------------------------------


def _path_to_tool_name(path: str, method: str) -> str:
    """Convert an API path + method to a deterministic tool name.

    Examples:
        /api/dtao/pool/latest/v1       → dtao_pool_latest
        /api/v1/live/blocks/{height}   → live_blocks_by_height
        /api/otc/listing/history/v2    → otc_listing_history_v2
        POST /api/seal_blob/v1         → post_seal_blob
    """
    # Strip /api/ prefix
    name = path
    if name.startswith("/api/"):
        name = name[5:]

    # Split into segments
    segments = [s for s in name.split("/") if s]

    # Remove leading "v1" segment (for /api/v1/... paths)
    if segments and segments[0] == "v1":
        segments = segments[1:]

    # Handle trailing version: remove v1, keep v2+
    if segments and re.match(r"^v(\d+)$", segments[-1]):
        version = segments[-1]
        ver_num = int(version[1:])
        if ver_num == 1:
            segments = segments[:-1]
        # v2+ stays

    # Replace {param} with by_param
    processed = []
    for seg in segments:
        m = re.match(r"^\{(.+)\}$", seg)
        if m:
            processed.append(f"by_{m.group(1)}")
        else:
            # Replace hyphens with underscores
            processed.append(seg.replace("-", "_"))

    tool_name = "_".join(processed)

    # Prefix POST methods
    if method == "post":
        tool_name = f"post_{tool_name}"

    return tool_name


# ---------------------------------------------------------------------------
# Build tool registry from spec
# ---------------------------------------------------------------------------


def _build_param_schema(spec: dict, parameters: list) -> dict:
    """Build a JSON Schema object from OpenAPI parameters."""
    properties = {}
    required = []

    for param in parameters:
        name = param["name"]
        param_schema = param.get("schema", {"type": "string"})
        # Resolve $ref for enum types etc.
        param_schema = _resolve_schema(spec, param_schema)
        # Remove nullable (not valid JSON Schema for MCP)
        param_schema.pop("nullable", None)
        # Remove format (not needed for MCP tool schema)
        param_schema.pop("format", None)

        # Add description if present
        if "description" in param:
            param_schema["description"] = param["description"]

        # Note where this param goes (path vs query) for call_tool
        param_schema["x-param-in"] = param.get("in", "query")

        properties[name] = param_schema
        if param.get("required"):
            required.append(name)

    schema = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


def _build_body_schema(spec: dict, request_body: dict) -> dict:
    """Build a JSON Schema from an OpenAPI requestBody."""
    content = request_body.get("content", {})
    json_content = content.get("application/json", {})
    body_schema = json_content.get("schema", {})
    resolved = _resolve_schema(spec, body_schema)
    # Mark all body properties
    if "properties" in resolved:
        for prop_schema in resolved["properties"].values():
            prop_schema["x-param-in"] = "body"
    return resolved


def _build_tools(spec: dict) -> dict:
    """Parse the spec and return {tool_name: {tool, path, method, ...}}."""
    registry = {}
    paths = spec.get("paths", {})

    for path, path_item in paths.items():
        # Skip WebSocket endpoint
        if path == WEBSOCKET_PATH:
            continue

        for method in ("get", "post", "put", "patch", "delete"):
            if method not in path_item:
                continue

            operation = path_item[method]
            tool_name = _path_to_tool_name(path, method)

            # Build description from tags + path
            tags = operation.get("tags", [])
            tag_str = ", ".join(tags)
            # Get the 200-level response description if available
            responses = operation.get("responses", {})
            resp_200 = responses.get("200", {})
            resp_desc = resp_200.get("description", "")

            description = f"[{tag_str}] {method.upper()} {path}"
            if resp_desc:
                description += f" - {resp_desc}"

            # Build input schema
            parameters = operation.get("parameters", [])
            request_body = operation.get("requestBody")

            if request_body:
                input_schema = _build_body_schema(spec, request_body)
            elif parameters:
                input_schema = _build_param_schema(spec, parameters)
            else:
                input_schema = {"type": "object", "properties": {}}

            tool = Tool(
                name=tool_name,
                description=description,
                inputSchema=input_schema,
            )

            registry[tool_name] = {
                "tool": tool,
                "path": path,
                "method": method,
                "has_body": request_body is not None,
            }

    return registry


# ---------------------------------------------------------------------------
# MCP Server setup
# ---------------------------------------------------------------------------


def create_server():
    load_dotenv()
    spec = _load_spec()
    registry = _build_tools(spec)
    server = Server(
        "taostats-mcp",
        instructions=(
            "You are querying the Taostats API for Bittensor network data.\n\n"
            "IMPORTANT TERMINOLOGY:\n"
            "- 'Subnet' and 'netuid' are the same thing. When users ask about subnets, "
            "use the 'netuid' parameter in API calls.\n"
            "- 'Delegation' and 'staking' are interchangeable terms.\n"
            "- Staking alpha tokens is also referred to as 'buying'. "
            "Unstaking alpha tokens is also referred to as 'selling'.\n\n"
            "IMPORTANT DATA FORMATTING:\n"
            "- All TAO and alpha token values returned by the API are in RAO (the smallest unit). "
            "Divide by 1e9 to convert to TAO or alpha before displaying to the user. "
            "For example, 1000000000 RAO = 1.0 TAO.\n"
            "- Addresses are available in both SS58 and hex formats. "
            "Always display the SS58 address format to the user, never the raw hex.\n\n"
            "For additional context on the Bittensor network and API fields, "
            "refer to https://docs.taostats.io"
        ),
    )

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return [entry["tool"] for entry in registry.values()]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict) -> list[TextContent]:
        api_key = os.environ.get("TAOSTATS_API_KEY")
        if not api_key:
            return [
                TextContent(
                    type="text",
                    text="Error: TAOSTATS_API_KEY environment variable is not set. "
                    "Get an API key from https://taostats.io and set it.",
                )
            ]

        entry = registry.get(name)
        if not entry:
            return [
                TextContent(
                    type="text",
                    text=f"Error: Unknown tool '{name}'.",
                )
            ]

        path_template = entry["path"]
        method = entry["method"]
        has_body = entry["has_body"]

        # Separate arguments into path params, query params, and body
        path_params = {}
        query_params = {}
        body_params = {}
        input_schema = entry["tool"].inputSchema

        if has_body:
            # For POST with requestBody, everything goes in the body
            body_params = arguments
        else:
            # Check each argument's x-param-in from the schema
            props = input_schema.get("properties", {})
            for arg_name, arg_value in arguments.items():
                param_in = props.get(arg_name, {}).get("x-param-in", "query")
                if param_in == "path":
                    path_params[arg_name] = arg_value
                else:
                    query_params[arg_name] = arg_value

        # Substitute path parameters
        url_path = path_template
        for param_name, param_value in path_params.items():
            url_path = url_path.replace(f"{{{param_name}}}", str(param_value))

        url = f"{BASE_URL}{url_path}"

        headers = {"Authorization": api_key}

        async with httpx.AsyncClient(timeout=30.0) as client:
            try:
                if method == "post":
                    response = await client.post(
                        url,
                        headers=headers,
                        json=body_params,
                    )
                else:
                    response = await client.get(
                        url,
                        headers=headers,
                        params=query_params,
                    )

                # Try to parse as JSON
                try:
                    result = response.json()
                    text = json.dumps(result, indent=2)
                except Exception:
                    text = response.text

                if response.status_code >= 400:
                    return [
                        TextContent(
                            type="text",
                            text=f"API Error (HTTP {response.status_code}):\n{text}",
                        )
                    ]

                return [TextContent(type="text", text=text)]

            except httpx.TimeoutException:
                return [
                    TextContent(
                        type="text",
                        text="Error: Request timed out after 30 seconds.",
                    )
                ]
            except httpx.RequestError as exc:
                return [
                    TextContent(
                        type="text",
                        text=f"Error: HTTP request failed: {exc}",
                    )
                ]

    return server


async def run():
    server = create_server()
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main_entry():
    import asyncio
    asyncio.run(run())


if __name__ == "__main__":
    main_entry()
