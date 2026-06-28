from __future__ import annotations

import argparse
import contextlib
from collections.abc import AsyncIterator

import uvicorn
from starlette.applications import Starlette

from .server import client, mcp


def build_app() -> Starlette:
    streamable_app = mcp.streamable_http_app()
    sse_app = mcp.sse_app()

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        async with contextlib.AsyncExitStack() as stack:
            # Chain the inner apps' lifespans so their session managers start.
            if getattr(streamable_app, "router", None) and streamable_app.router.lifespan_context:
                await stack.enter_async_context(streamable_app.router.lifespan_context(streamable_app))
            if getattr(sse_app, "router", None) and sse_app.router.lifespan_context:
                await stack.enter_async_context(sse_app.router.lifespan_context(sse_app))
            try:
                yield
            finally:
                await client.close()

    combined_routes = list(streamable_app.routes) + list(sse_app.routes)
    return Starlette(routes=combined_routes, lifespan=lifespan)


def main() -> None:
    p = argparse.ArgumentParser(description="MCP server for Statistics Sweden (SCB)")
    p.add_argument("--transport", choices=["http", "stdio"], default="http")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    args = p.parse_args()

    if args.transport == "stdio":
        mcp.run("stdio")
        return

    uvicorn.run(build_app(), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
