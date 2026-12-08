"""Servidor MCP v2 (Streamable HTTP stateless + MRTR) da Central de Salas."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.request_state import RequestStateSecurity
from mcp.shared.exceptions import MCPError
from mcp_types import (
    INVALID_PARAMS,
    MISSING_REQUIRED_CLIENT_CAPABILITY,
    ClientCapabilities,
    ElicitationCapability,
    ElicitRequest,
    ElicitRequestFormParams,
    ElicitResult,
    FormElicitationCapability,
    InputRequiredResult,
    MissingRequiredClientCapabilityErrorData,
)
from pydantic import BaseModel
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from dominio import ERRO_SEM_ALTERNATIVA, ErroDominio, RepositorioSalas

TTL_REQUEST_STATE_SEGUNDOS = 900.0  # 15 minutos (faixa exigida: 5 a 30 minutos)
CHAVE_ELICITATION = "escolha_de_sala"


class SalaOut(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[SalaOut]


class ConflitoOut(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    livre: bool
    conflitos: list[ConflitoOut]


class ReservaOut(BaseModel):
    reserva: str | None = None
    reservado: bool = True
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


def _carregar_segredo_request_state() -> str:
    segredo = os.environ.get("REQUEST_STATE_SECRET", "").strip()
    if len(segredo.encode("utf-8")) < 32:
        print(
            "ERRO: defina a variavel de ambiente REQUEST_STATE_SECRET com pelo menos 32 bytes.\n"
            'Gere uma chave com: python3 -c "import secrets; print(secrets.token_hex(32))"',
            file=sys.stderr,
            flush=True,
        )
        raise SystemExit(1)
    return segredo


def _resolver_diretorio_dados() -> Path:
    custom = os.environ.get("DADOS_DIR")
    if custom:
        return Path(custom).resolve()
    return (Path(__file__).resolve().parent.parent / "dados").resolve()


def _exigir_capability_elicitation_form(ctx: Context[Any, Any]) -> None:
    caps = ctx.client_capabilities
    elicitation = caps.elicitation if caps is not None else None
    if elicitation is not None and elicitation.form is not None:
        return

    dados = MissingRequiredClientCapabilityErrorData(
        required_capabilities=ClientCapabilities(
            elicitation=ElicitationCapability(form=FormElicitationCapability())
        )
    )
    raise MCPError(
        code=MISSING_REQUIRED_CLIENT_CAPABILITY,
        message="Client did not declare the form elicitation capability required by reservar_sala",
        data=dados.model_dump(by_alias=True, mode="json", exclude_none=True),
    )


class _LogRequestsStderrMiddleware:
    """Registra no stderr metodo, id e traceparent de todo request MCP recebido."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or scope.get("method") != "POST":
            await self._app(scope, receive, send)
            return

        chunks: list[bytes] = []
        more_body = True
        while more_body:
            message = await receive()
            if message["type"] == "http.request":
                chunks.append(message.get("body", b""))
                more_body = message.get("more_body", False)
            else:
                more_body = False

        raw_body = b"".join(chunks)
        self._log_body(raw_body)

        entregue = False

        async def replay_receive() -> Message:
            nonlocal entregue
            if not entregue:
                entregue = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            return {"type": "http.disconnect"}

        await self._app(scope, replay_receive, send)

    @staticmethod
    def _log_body(raw_body: bytes) -> None:
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception:
            print("[mcp] body invalido (nao JSON)", file=sys.stderr, flush=True)
            return

        if not isinstance(payload, dict):
            return

        method = payload.get("method", "-")
        req_id = payload.get("id", "-")
        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        traceparent = meta.get("traceparent", "-")
        alvo = params.get("name") or params.get("uri") or "-"
        is_retry = "requestState" in params or "inputResponses" in params

        print(
            f"[mcp] method={method} id={req_id} target={alvo} retry={is_retry} traceparent={traceparent}",
            file=sys.stderr,
            flush=True,
        )


def criar_servidor(repo: RepositorioSalas, segredo: str) -> MCPServer:
    seguranca_estado = RequestStateSecurity(
        keys=[segredo],
        ttl=TTL_REQUEST_STATE_SEGUNDOS,
    )
    server = MCPServer(
        name="central-de-salas",
        version="1.0.0",
        request_state_security=seguranca_estado,
    )

    @server.tool(description="Lista todas as salas com capacidade e recursos.")
    def listar_salas() -> ListaDeSalas:
        return ListaDeSalas(salas=[SalaOut(**s.to_dict()) for s in repo.listar_salas()])

    @server.tool(description="Diz se uma sala esta livre no intervalo, e quais reservas conflitam.")
    def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
        try:
            conflitos = repo.consultar_conflitos(sala, inicio, fim)
        except ErroDominio as exc:
            raise ToolError(str(exc)) from exc

        return Disponibilidade(
            sala=sala,
            livre=len(conflitos) == 0,
            conflitos=[
                ConflitoOut(
                    id=c.id,
                    inicio=c.inicio,
                    fim=c.fim,
                    responsavel=c.responsavel,
                )
                for c in conflitos
            ],
        )

    @server.tool(description="Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar.")
    def reservar_sala(
        sala: str,
        inicio: str,
        fim: str,
        responsavel: str,
        ctx: Context[Any, Any],
    ) -> ReservaOut | InputRequiredResult:
        # Caminho de retry MRTR: RequestStateBoundary ja validou integridade AES-GCM,
        # expiracao, audience e binding dos argumentos originais.
        if ctx.request_state is not None:
            try:
                selado = json.loads(ctx.request_state)
                alternativas_seladas = list(selado["alternativas"])
                inicio_selado = str(selado["inicio"])
                fim_selado = str(selado["fim"])
                responsavel_selado = str(selado["responsavel"])
            except Exception as exc:
                raise MCPError(code=INVALID_PARAMS, message="Invalid or expired requestState") from exc

            respostas = ctx.input_responses or {}
            resposta = respostas.get(CHAVE_ELICITATION)
            if not isinstance(resposta, ElicitResult):
                raise MCPError(code=INVALID_PARAMS, message="Missing or invalid elicitation response")

            if resposta.action in ("decline", "cancel"):
                return ReservaOut(
                    reserva=None,
                    reservado=False,
                    sala=None,
                    inicio=None,
                    fim=None,
                    responsavel=None,
                    politica=None,
                    motivo="recusado",
                )

            conteudo = resposta.content if isinstance(resposta.content, dict) else {}
            sala_escolhida = conteudo.get("sala")
            if not isinstance(sala_escolhida, str) or sala_escolhida not in alternativas_seladas:
                raise ToolError(f"Alternativa invalida: {sala_escolhida}")

            try:
                criada = repo.criar_reserva(sala_escolhida, inicio_selado, fim_selado, responsavel_selado)
            except ErroDominio as exc:
                raise ToolError(str(exc)) from exc

            return ReservaOut(
                reserva=criada.id,
                reservado=True,
                sala=criada.sala,
                inicio=criada.inicio,
                fim=criada.fim,
                responsavel=criada.responsavel,
                politica=repo.versao_politica,
                motivo=None,
            )

        # Primeira tentativa: valida dominio/politica e checa conflitos
        try:
            conflitos = repo.consultar_conflitos(sala, inicio, fim)
        except ErroDominio as exc:
            raise ToolError(str(exc)) from exc

        if not conflitos:
            try:
                criada = repo.criar_reserva(sala, inicio, fim, responsavel)
            except ErroDominio as exc:
                raise ToolError(str(exc)) from exc
            return ReservaOut(
                reserva=criada.id,
                reservado=True,
                sala=criada.sala,
                inicio=criada.inicio,
                fim=criada.fim,
                responsavel=criada.responsavel,
                politica=repo.versao_politica,
                motivo=None,
            )

        # Conflito: calcula alternativas antes de exigir elicitation
        alternativas = repo.calcular_alternativas(sala, inicio, fim)
        if not alternativas:
            raise ToolError(ERRO_SEM_ALTERNATIVA)

        # So envia elicitation se o cliente declarou elicitation em form mode
        _exigir_capability_elicitation_form(ctx)

        schema_plano: dict[str, Any] = {
            "type": "object",
            "properties": {
                "sala": {
                    "type": "string",
                    "title": "Sala",
                    "description": "Sala alternativa escolhida",
                    "enum": alternativas,
                }
            },
            "required": ["sala"],
        }
        estado_plano = json.dumps(
            {
                "sala": sala,
                "inicio": inicio,
                "fim": fim,
                "responsavel": responsavel,
                "alternativas": alternativas,
            },
            separators=(",", ":"),
        )
        return InputRequiredResult(
            input_requests={
                CHAVE_ELICITATION: ElicitRequest(
                    params=ElicitRequestFormParams(
                        message="A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa.",
                        requested_schema=schema_plano,
                    )
                )
            },
            request_state=estado_plano,
        )

    @server.resource("politica://uso", mime_type="text/markdown")
    def politica_de_uso() -> str:
        return repo.politica_texto

    return server


def criar_app(host: str = "127.0.0.1", mcp_path: str = "/mcp") -> ASGIApp:
    segredo = _carregar_segredo_request_state()
    repo = RepositorioSalas(_resolver_diretorio_dados())
    mcp_server = criar_servidor(repo, segredo)
    starlette_app = mcp_server.streamable_http_app(
        streamable_http_path=mcp_path,
        json_response=True,
        stateless_http=True,
        host=host,
    )
    return _LogRequestsStderrMiddleware(starlette_app)


def main() -> None:
    host = os.environ.get("MCP_HOST", "127.0.0.1")
    port = int(os.environ.get("MCP_PORT", "7301"))
    mcp_path = os.environ.get("MCP_PATH", "/mcp")
    app = criar_app(host=host, mcp_path=mcp_path)
    print(f"[mcp] ouvindo em http://{host}:{port}{mcp_path}", file=sys.stderr, flush=True)
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
