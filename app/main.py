"""Main module for the IBKR MCP Server."""

from fastapi import FastAPI
from fastapi_mcp import FastApiMCP
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from app.api import gateway
from app.api.ibkr import ibkr_router
from app.core.setup_logging import setup_logging
from app.core.accounts import remote_desktop_access
from app.util.terminal import terminal_link

logger = setup_logging()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Lifespan events for the application."""
    import asyncio
    from app.core.config import get_config

    port = getattr(app.state, "port", 8000)
    logger.info(f"Starting IBKR API/MCP Server on port {port}...")

    cfg = get_config()
    logger.info(
        f"IBKR Gateway readonly={cfg.ib_gateway_readonly} "
        f"(change with --read-only-api=false)"
    )
    logger.info(f"MCP transport={cfg.mcp_transport} (change with --mcp-transport=sse)")

    # Mount MCP immediately so server can serve requests while gateways start in background
    if cfg.mcp_transport == "streamable-http":
        mcp.mount_http()
    else:
        mcp.mount_sse()

    # Start gateways in background; don't block server startup
    async def _start_gateways_background() -> None:
        try:
            results = await gateway.gateway_manager.start_all_gateways()
            started = [aid for aid, ok in results.items() if ok]
            failed = [aid for aid, ok in results.items() if not ok]
            for account_id in started:
                account = gateway.gateway_manager.registry.get(account_id)
                if account is not None:
                    access_type, access_port = remote_desktop_access(account)
                    url = f"{access_type}://localhost:{access_port}"
                    image = account.docker_image
                else:
                    url = "http://localhost:8000"
                    image = "unknown"
                logger.info(
                    f"IBKR Gateway for account {account_id} started successfully! "
                    f"Image: {image} Access: {terminal_link(url)}"
                )
            for account_id in failed:
                logger.error(f"Failed to start IBKR Gateway for account {account_id}.")
            if not started:
                logger.error("Failed to start any IBKR Gateway.")
        except Exception:
            logger.exception("Error starting IBKR Gateways.")

    asyncio.create_task(_start_gateways_background())

    yield

    # Shutdown
    logger.info("Shutting down IBKR MCP Server...")

    # Cleanup gateway
    try:
        await gateway.gateway_manager.cleanup()
    except Exception:
        logger.exception("Error during cleanup.")


app = FastAPI(
    title="IBKR MCP Server",
    description="Interactive Brokers MCP Server",
    version="1.0.0",
    docs_url="/docs",
    lifespan=lifespan,
)

# Include routers
app.include_router(gateway.router)
app.include_router(ibkr_router)


@app.get("/", tags=["root"])
def read_root() -> dict:
    """Return the root endpoint."""
    return {
        "message": "Welcome to the IBKR MCP Server",
        "docs": "/docs",
        "gateway_endpoints": "/gateway",
    }


# MCP server, attached to the FastAPI app
mcp = FastApiMCP(app, exclude_tags=["root"])

# Patch MCP tool schemas to accept dicts for filters/criteria instead of strings
for tool in mcp.tools:
    if tool.name in ("get_options_chain", "get_filtered_options_chain"):
        props = tool.inputSchema.get("properties", {})
        if "filters" in props:
            props["filters"] = {
                "anyOf": [
                    {"type": "object"},
                    {"type": "null"},
                ],
                "description": "Filters as a dict (e.g., {'trading_class': ['SPXW'], 'expirations': ['20250505'], 'strikes': [5490], 'rights': ['C']})",
                "title": "filters",
            }
        if "criteria" in props:
            props["criteria"] = {
                "anyOf": [
                    {"type": "object"},
                    {"type": "null"},
                ],
                "description": "Criteria as a dict (e.g., {'min_delta': -0.06, 'max_delta': -0.04})",
                "title": "criteria",
            }
    if tool.name == "get_contract_details":
        props = tool.inputSchema.get("properties", {})
        if "contract_id" not in props:
            props["contract_id"] = {
                "anyOf": [{"type": "integer"}, {"type": "null"}],
                "description": "Contract ID to get details for (optional if symbol is provided)",
                "title": "Contract Id",
            }
        for field in ("symbol", "sec_type", "exchange", "currency", "options"):
            if field in props:
                props[field] = {"anyOf": [dict(props[field]), {"type": "null"}]}
        required = tool.inputSchema.get("required", [])
        if "symbol" in required:
            required.remove("symbol")
        if "sec_type" in required:
            required.remove("sec_type")
        tool.inputSchema["required"] = required
    if tool.name == "get_market_data":
        props = tool.inputSchema.get("properties", {})
        if "contract_ids" in props:
            props["contract_ids"] = {
                "anyOf": [
                    {"type": "array", "items": {"type": "integer"}},
                    {"type": "integer"},
                    {"type": "null"},
                ],
                "description": "One or more contract IDs. Pass a single int or a list of ints.",
                "title": "contract_ids",
            }
