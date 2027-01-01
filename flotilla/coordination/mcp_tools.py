"""flotilla mcp-tools: the board tools of flotilla/coordination/tools.py as a stdio MCP server, for drivers whose agent takes MCP servers.

It speaks the initialize handshake (protocol 2025-11-25): server/discover, the 2026-07-28 opening, is answered with
method not found, as a server without it answers, so the client falls back to initialize.
"""

import os
from typing import Any

import anyio
import mcp_types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.shared.message import SessionMessage

from flotilla.coordination.tool_results import unknown_tool
from flotilla.coordination.tools import tool_names_for, tools_for
from flotilla.server import Config

DISCOVER = "server/discover"


def build(config: Config, role: str = "worker") -> Server:
    """Return the MCP server whose tools are the board tools of a session with this role, answered by flotilla serve."""
    tools = {each.name: each for each in tools_for(role)}
    serve_socket = config.state / "flotilla.sock"
    flotilla_id = os.environ.get("FLOTILLA_ID")
    delegate_id = os.environ.get("FLOTILLA_DELEGATE")
    visible = [tools[name] for name in tool_names_for(role, delegate_id=delegate_id)]

    async def list_tools(ctx, params) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=each.name,
                    description=each.description,
                    input_schema=each.schema,
                )
                for each in visible
            ]
        )

    async def call_tool(
        ctx, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        tool = tools.get(params.name)
        if tool is None:
            ok, text = False, unknown_tool(params.name)
        else:
            ok, text = await tool.call(
                serve_socket,
                flotilla_id,
                params.arguments or {},
                delegate_id=delegate_id,
            )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=text)], is_error=not ok
        )

    def input_schema(name: str) -> dict[str, Any] | None:
        return tools[name].schema if name in tools else None

    return Server(
        name="flotilla",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
        get_tool_input_schema=input_schema,
    )


async def serve_stdio(server: Server) -> None:
    """Serve the client on stdin and stdout, answering server/discover with method not found before the SDK sees it."""
    async with stdio_server() as (read_stream, write_stream):
        send, receive = anyio.create_memory_object_stream(0)

        async def refuse_discover() -> None:
            async with send:
                async for item in read_stream:
                    message = getattr(item, "message", None)
                    if (
                        isinstance(message, types.JSONRPCRequest)
                        and message.method == DISCOVER
                    ):
                        error = types.ErrorData(
                            code=types.METHOD_NOT_FOUND,
                            message=f"Method not found: {DISCOVER}",
                        )
                        await write_stream.send(
                            SessionMessage(
                                types.JSONRPCError(
                                    jsonrpc="2.0", id=message.id, error=error
                                )
                            )
                        )
                    else:
                        await send.send(item)

        async with anyio.create_task_group() as group:
            group.start_soon(refuse_discover)
            await server.run(
                receive, write_stream, server.create_initialization_options()
            )
            group.cancel_scope.cancel()


def run(config: Config, role: str = "worker") -> int:
    """Run flotilla mcp-tools until the client closes stdin."""
    anyio.run(serve_stdio, build(config, role))
    return 0
