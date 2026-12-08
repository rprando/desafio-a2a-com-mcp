"""Cliente/Host MCP v2 (Streamable HTTP stateless, revisao 2026-07-28) do agente.

Nao usa callback automatico de elicitation: devolve respostas `input_required`
cruas para que a camada da Ponte pause a Task A2A e guarde o `requestState`
de forma opaca.
"""

from __future__ import annotations

import re
import secrets
from typing import Any

import httpx2

PROTOCOLO_MCP = "2026-07-28"
CLIENT_INFO = {"name": "agente-central-de-salas", "version": "1.0.0"}
CLIENT_CAPABILITIES = {"elicitation": {"form": {}}}
URI_POLITICA = "politica://uso"

_TRACEPARENT_RE = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$", re.IGNORECASE)


def propagar_traceparent(traceparent: str | None) -> str | None:
    """Mantem o mesmo trace-id recebido do cliente A2A e gera um novo span-id."""
    if not traceparent:
        return None
    valor = traceparent.strip()
    match = _TRACEPARENT_RE.match(valor)
    if not match:
        return valor
    versao, trace_id, _, flags = match.groups()
    novo_span_id = secrets.token_hex(8)
    return f"{versao.lower()}-{trace_id.lower()}-{novo_span_id}-{flags.lower()}"


def _extrair_versao_politica(texto: str) -> str:
    for linha in texto.splitlines():
        linha = linha.strip()
        if not linha:
            continue
        match = re.match(r"^versao:\s*(.+)$", linha, flags=re.IGNORECASE)
        if match:
            return match.group(1).strip()
        break
    raise RuntimeError("Nao foi possivel extrair versao do resource politica://uso")


class ErroProtocoloMCP(Exception):
    """Erro JSON-RPC ou de transporte retornado pelo servidor MCP."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class HostMCP:
    """Host MCP stateless que descobre tools, le a politica e executa chamadas/retries."""

    def __init__(self, mcp_url: str) -> None:
        self._mcp_url = mcp_url
        self._http = httpx2.AsyncClient(timeout=30.0)
        self._proximo_id = 1
        self._tools_descobertas: dict[str, dict[str, Any]] = {}
        self._versao_politica: str | None = None

    async def aclose(self) -> None:
        await self._http.aclose()

    @property
    def versao_politica(self) -> str:
        if self._versao_politica is None:
            raise RuntimeError("Politica ainda nao carregada do servidor MCP")
        return self._versao_politica

    def _gerar_id(self) -> int:
        atual = self._proximo_id
        self._proximo_id += 1
        return atual

    async def _enviar_rpc(
        self,
        method: str,
        params: dict[str, Any],
        *,
        mcp_name: str | None = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "io.modelcontextprotocol/protocolVersion": PROTOCOLO_MCP,
            "io.modelcontextprotocol/clientInfo": CLIENT_INFO,
            "io.modelcontextprotocol/clientCapabilities": CLIENT_CAPABILITIES,
        }
        tp_propagado = propagar_traceparent(traceparent)
        if tp_propagado:
            meta["traceparent"] = tp_propagado

        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOLO_MCP,
            "Mcp-Method": method,
        }
        if mcp_name is not None:
            headers["Mcp-Name"] = mcp_name

        corpo = {
            "jsonrpc": "2.0",
            "id": self._gerar_id(),
            "method": method,
            "params": {**params, "_meta": meta},
        }

        resp = await self._http.post(self._mcp_url, json=corpo, headers=headers)
        try:
            payload = resp.json()
        except Exception as exc:
            raise ErroProtocoloMCP(-32603, f"Resposta invalida do servidor MCP (HTTP {resp.status_code})") from exc

        if "error" in payload and payload["error"]:
            err = payload["error"]
            raise ErroProtocoloMCP(
                int(err.get("code", -32603)),
                str(err.get("message", "Erro MCP")),
                err.get("data"),
            )

        resultado = payload.get("result")
        if not isinstance(resultado, dict):
            raise ErroProtocoloMCP(-32603, "Resposta MCP sem objeto result")
        return resultado

    async def garantir_descoberta(self, traceparent: str | None = None) -> None:
        """Executa tools/list e resources/read (politica://uso) antes da primeira chamada."""
        if not self._tools_descobertas:
            lista = await self._enviar_rpc("tools/list", {}, traceparent=traceparent)
            tools = lista.get("tools") or []
            self._tools_descobertas = {t["name"]: t for t in tools if isinstance(t, dict) and "name" in t}

        if self._versao_politica is None:
            recurso = await self._enviar_rpc(
                "resources/read",
                {"uri": URI_POLITICA},
                mcp_name=URI_POLITICA,
                traceparent=traceparent,
            )
            contents = recurso.get("contents") or []
            texto = contents[0].get("text", "") if contents and isinstance(contents[0], dict) else ""
            self._versao_politica = _extrair_versao_politica(texto)

    async def chamar_tool(
        self,
        nome: str,
        arguments: dict[str, Any],
        *,
        traceparent: str | None = None,
        input_responses: dict[str, Any] | None = None,
        request_state: str | None = None,
    ) -> dict[str, Any]:
        """Executa tools/call (inicial ou retry com id novo) e devolve o result cru."""
        await self.garantir_descoberta(traceparent=traceparent)
        if nome not in self._tools_descobertas:
            raise ErroProtocoloMCP(-32602, f"Tool nao descoberta no servidor MCP: {nome}")

        params: dict[str, Any] = {
            "name": nome,
            "arguments": arguments,
        }
        if input_responses is not None:
            params["inputResponses"] = input_responses
        if request_state is not None:
            params["requestState"] = request_state

        return await self._enviar_rpc(
            "tools/call",
            params,
            mcp_name=nome,
            traceparent=traceparent,
        )
