"""Servidor A2A v1.0 (Agent Card + JSON-RPC SendMessage/GetTask) do agente."""

from __future__ import annotations

import os
import sys
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mcp_host import HostMCP
from ponte import ErroA2A, GerenciadorPonte


def _construir_agent_card(public_a2a_url: str) -> dict[str, Any]:
    return {
        "name": "Central de Salas",
        "description": "Reserva salas de reuniao da Hill Valley Tech.",
        "provider": {
            "organization": "Hill Valley Tech",
            "url": "https://hillvalley.example",
        },
        "version": "1.0.0",
        "supportedInterfaces": [
            {
                "url": public_a2a_url,
                "protocolBinding": "JSONRPC",
                "protocolVersion": "1.0",
            }
        ],
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
            "extendedAgentCard": False,
        },
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [
            {
                "id": "reservar-sala",
                "name": "Reservar sala",
                "description": "Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar.",
                "tags": ["salas", "agenda"],
                "inputModes": ["text/plain"],
                "outputModes": ["text/plain"],
                "examples": [
                    "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
                ],
            }
        ],
    }


def _erro_jsonrpc(req_id: Any, code: int, message: str) -> JSONResponse:
    return JSONResponse(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        },
        status_code=200,
    )


def criar_app(
    *,
    mcp_url: str = "http://127.0.0.1:7301/mcp",
    public_a2a_url: str = "http://127.0.0.1:7300/a2a",
    a2a_path: str = "/a2a",
) -> Starlette:
    host_mcp = HostMCP(mcp_url)
    ponte = GerenciadorPonte(host_mcp)
    agent_card = _construir_agent_card(public_a2a_url)

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        try:
            yield
        finally:
            await host_mcp.aclose()

    async def get_agent_card(_request: Request) -> JSONResponse:
        return JSONResponse(agent_card, status_code=200)

    async def post_a2a(request: Request) -> JSONResponse:
        try:
            corpo = await request.json()
        except Exception:
            return _erro_jsonrpc(None, -32700, "Parse error")

        if not isinstance(corpo, dict) or corpo.get("jsonrpc") != "2.0" or "method" not in corpo:
            return _erro_jsonrpc(corpo.get("id") if isinstance(corpo, dict) else None, -32600, "Invalid Request")

        req_id = corpo.get("id")
        metodo = corpo.get("method")
        params = corpo.get("params") if isinstance(corpo.get("params"), dict) else {}
        traceparent = request.headers.get("traceparent")

        try:
            if metodo == "SendMessage":
                mensagem = params.get("message")
                if not isinstance(mensagem, dict):
                    return _erro_jsonrpc(req_id, -32602, "Parametro message obrigatorio")
                task = await ponte.processar_send_message(mensagem, traceparent=traceparent)
                return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": {"task": task}}, status_code=200)

            if metodo == "GetTask":
                task_id = params.get("id")
                if not isinstance(task_id, str) or not task_id:
                    return _erro_jsonrpc(req_id, -32602, "Parametro id obrigatorio")
                task = ponte.obter_task(task_id)
                return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": {"task": task}}, status_code=200)

            return _erro_jsonrpc(req_id, -32601, f"Metodo nao suportado: {metodo}")
        except ErroA2A as exc:
            return _erro_jsonrpc(req_id, exc.code, exc.message)
        except Exception as exc:
            print(f"[agente] erro inesperado em {metodo}: {exc}", file=sys.stderr, flush=True)
            return _erro_jsonrpc(req_id, -32603, "Internal error")

    return Starlette(
        routes=[
            Route("/.well-known/agent-card.json", get_agent_card, methods=["GET"]),
            Route(a2a_path, post_a2a, methods=["POST"]),
        ],
        lifespan=lifespan,
    )


def main() -> None:
    host = os.environ.get("AGENTE_HOST", "127.0.0.1")
    port = int(os.environ.get("AGENTE_PORT", "7300"))
    a2a_path = os.environ.get("A2A_PATH", "/a2a")
    mcp_url = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")
    public_a2a_url = os.environ.get("AGENT_PUBLIC_URL", f"http://{host}:{port}{a2a_path}")

    app = criar_app(mcp_url=mcp_url, public_a2a_url=public_a2a_url, a2a_path=a2a_path)
    print(f"[agente] ouvindo em http://{host}:{port}{a2a_path} -> MCP {mcp_url}", file=sys.stderr, flush=True)
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
