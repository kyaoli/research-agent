"""Launch a stdio subprocess or a single-worker Streamable HTTP MCP server."""

import argparse
import asyncio
import os
import subprocess
import sys
from contextlib import redirect_stdout

import uvicorn

from research_core import LibraryError
from research_core.observability import service_logging

from .config import load_service
from .server import bind_address, create_http_app, run_stdio


def _http_host() -> str:
    configured = os.environ.get("RESEARCH_MCP_HOST")
    requested = bind_address(configured) if configured else None
    if requested and requested.is_loopback:
        return str(requested)
    family = f"-{requested.version}" if requested else "-4"
    try:
        result = subprocess.run(["tailscale", "ip", family], capture_output=True, text=True, check=True, timeout=5)
        local = bind_address(result.stdout.strip())
    except ValueError:
        raise ValueError("Tailscale did not return a valid local address.") from None
    except (OSError, subprocess.SubprocessError):
        raise ValueError("Unable to discover the local Tailscale address.") from None
    if local.is_loopback or (requested and requested != local):
        raise ValueError("RESEARCH_MCP_HOST must match this machine's Tailscale address.")
    return str(local)


@service_logging()
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    args = parser.parse_args()
    try:
        with redirect_stdout(sys.stderr):
            service = load_service()
        if args.transport == "stdio":
            asyncio.run(run_stdio(service))
        else:
            host = _http_host()
            try:
                port = int(os.environ.get("RESEARCH_MCP_PORT") or "18127")
            except ValueError:
                raise ValueError("RESEARCH_MCP_PORT must be an integer.") from None
            app = create_http_app(service, host=host, port=port, token=os.environ.get("RESEARCH_MCP_TOKEN", ""))
            uvicorn.run(app, host=host, port=port, access_log=False, proxy_headers=False, use_colors=False)
    except LibraryError as error:
        message = error.message if error.code == "MIGRATION_REQUIRED" else "Unable to initialize the research library."
        print(message, file=sys.stderr)
        return 1
    except ValueError:
        print("Invalid MCP configuration. Check the binding, credentials, scope and model settings.", file=sys.stderr)
        return 1
    except Exception:
        print("Unable to start the research MCP server. Check its configuration and data access.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
