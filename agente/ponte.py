"""A Ponte: costura entre o estado de Task A2A v1.0 e o MRTR stateless do MCP v2."""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass, field
from typing import Any

from mcp_host import ErroProtocoloMCP, HostMCP

ESTADOS_TERMINAIS = frozenset(
    {
        "TASK_STATE_COMPLETED",
        "TASK_STATE_CANCELED",
        "TASK_STATE_FAILED",
    }
)


class ErroA2A(Exception):
    """Erro JSON-RPC no protocolo A2A."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class PausaMRTR:
    """Estado interno privado ligado a uma Task pausada (nunca serializado no A2A)."""

    request_state: str  # Opaco: guardar e ecoar sem nunca abrir ou modificar
    input_key: str
    alternativas: list[str]
    argumentos_originais: dict[str, str]
    traceparent: str | None = None


@dataclass
class TaskRecord:
    """Representacao publica de uma Task A2A v1.0 (jamais contem requestState)."""

    id: str
    context_id: str
    state: str
    status_message: dict[str, Any] | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        status: dict[str, Any] = {"state": self.state}
        if self.status_message is not None:
            status["message"] = self.status_message
        return {
            "id": self.id,
            "contextId": self.context_id,
            "status": status,
            "history": list(self.history),
            "artifacts": list(self.artifacts),
        }


def _novo_id(prefixo: str) -> str:
    return f"{prefixo}-{secrets.token_hex(6)}"


def _mensagem_agente(texto: str, task_id: str, context_id: str) -> dict[str, Any]:
    return {
        "messageId": _novo_id("msg"),
        "role": "ROLE_AGENT",
        "parts": [{"text": texto}],
        "taskId": task_id,
        "contextId": context_id,
    }


def _texto_de_mensagem(mensagem: dict[str, Any]) -> str:
    partes = mensagem.get("parts") or []
    textos = [p.get("text", "") for p in partes if isinstance(p, dict) and isinstance(p.get("text"), str)]
    return " ".join(textos).strip()


def parsear_pedido_reserva(texto: str) -> dict[str, str]:
    """Interpreta o formato fixo: reservar sala=<id> inicio=<iso> fim=<iso> responsavel=<nome>."""
    tokens = texto.strip().split()
    if not tokens or tokens[0].lower() != "reservar":
        raise ValueError(
            "Formato invalido. Esperado: reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>"
        )
    campos: dict[str, str] = {}
    for token in tokens[1:]:
        if "=" not in token:
            raise ValueError(f"Parametro malformado no pedido: {token}")
        chave, valor = token.split("=", 1)
        campos[chave.strip()] = valor.strip()

    obrigatorios = ("sala", "inicio", "fim", "responsavel")
    faltando = [c for c in obrigatorios if not campos.get(c)]
    if faltando:
        raise ValueError(f"Campos obrigatorios ausentes no pedido: {', '.join(faltando)}")

    return {c: campos[c] for c in obrigatorios}


def parsear_escolha(texto: str) -> str | None:
    """Interpreta o formato fixo: escolha=<id da sala> ou escolha=recusar."""
    limpo = texto.strip()
    if not limpo.startswith("escolha="):
        return None
    valor = limpo.split("=", 1)[1].strip()
    return valor or None


def _extrair_alternativas_elicitation(input_requests: dict[str, Any]) -> tuple[str, list[str]]:
    if not isinstance(input_requests, dict) or len(input_requests) != 1:
        raise ValueError("input_required deve trazer exatamente um inputRequest")
    chave = next(iter(input_requests))
    pedido = input_requests[chave]
    params = pedido.get("params") if isinstance(pedido, dict) else None
    schema = params.get("requestedSchema") if isinstance(params, dict) else None
    props = schema.get("properties") if isinstance(schema, dict) else None
    campo_sala = props.get("sala") if isinstance(props, dict) else None
    if not isinstance(campo_sala, dict):
        raise ValueError("requestedSchema sem propriedade sala")

    if isinstance(campo_sala.get("enum"), list):
        alternativas = [str(item) for item in campo_sala["enum"]]
    elif "const" in campo_sala:
        alternativas = [str(campo_sala["const"])]
    else:
        raise ValueError("requestedSchema.properties.sala sem enum nem const")

    return chave, alternativas


def _texto_de_content_mcp(resultado: dict[str, Any]) -> str:
    content = resultado.get("content") or []
    return " ".join(
        bloco.get("text", "") for bloco in content if isinstance(bloco, dict) and isinstance(bloco.get("text"), str)
    ).strip()


class GerenciadorPonte:
    """Coordena Tasks A2A e a ponte MRTR com o HostMCP."""

    def __init__(self, host_mcp: HostMCP) -> None:
        self._mcp = host_mcp
        self._tasks: dict[str, TaskRecord] = {}
        # Mapa separado das Tasks publicas para garantir zero vazamento do requestState
        self._pausas_por_task: dict[str, PausaMRTR] = {}

    def obter_task(self, task_id: str) -> dict[str, Any]:
        task = self._tasks.get(task_id)
        if task is None:
            raise ErroA2A(-32602, f"Task nao encontrada: {task_id}")
        return task.to_dict()

    async def processar_send_message(
        self,
        mensagem: dict[str, Any],
        *,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        task_id = mensagem.get("taskId")
        if task_id:
            return await self._continuar_task(str(task_id), mensagem, traceparent=traceparent)
        return await self._iniciar_task(mensagem, traceparent=traceparent)

    async def _iniciar_task(
        self,
        mensagem: dict[str, Any],
        *,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        task = TaskRecord(
            id=_novo_id("task"),
            context_id=str(mensagem.get("contextId") or _novo_id("ctx")),
            state="TASK_STATE_SUBMITTED",
            history=[dict(mensagem)],
        )
        self._tasks[task.id] = task

        # Transicao explicita SUBMITTED -> WORKING
        task.state = "TASK_STATE_WORKING"

        texto = _texto_de_mensagem(mensagem)
        try:
            argumentos = parsear_pedido_reserva(texto)
        except ValueError as exc:
            self._finalizar_com_falha(task, str(exc))
            return task.to_dict()

        try:
            resultado_mcp = await self._mcp.chamar_tool(
                "reservar_sala",
                argumentos,
                traceparent=traceparent,
            )
        except ErroProtocoloMCP as exc:
            self._finalizar_com_falha(task, exc.message)
            return task.to_dict()

        self._aplicar_resultado_mcp(task, resultado_mcp, argumentos, traceparent=traceparent)
        return task.to_dict()

    async def _continuar_task(
        self,
        task_id: str,
        mensagem: dict[str, Any],
        *,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        task = self._tasks.get(task_id)
        if task is None:
            raise ErroA2A(-32602, f"Task nao encontrada: {task_id}")

        if task.state in ESTADOS_TERMINAIS:
            raise ErroA2A(-32602, f"Task {task_id} ja esta em estado terminal ({task.state})")

        pausa = self._pausas_por_task.get(task_id)
        if task.state != "TASK_STATE_INPUT_REQUIRED" or pausa is None:
            raise ErroA2A(-32602, f"Task {task_id} nao esta aguardando entrada")

        task.history.append(dict(mensagem))
        escolha = parsear_escolha(_texto_de_mensagem(mensagem))

        # Escolha fora do enum mantem a Task em TASK_STATE_INPUT_REQUIRED e repete as alternativas
        if escolha != "recusar" and (escolha is None or escolha not in pausa.alternativas):
            linha_alternativas = f"alternativas: {', '.join(pausa.alternativas)}"
            msg = _mensagem_agente(linha_alternativas, task.id, task.context_id)
            task.state = "TASK_STATE_INPUT_REQUIRED"
            task.status_message = msg
            task.history.append(msg)
            return task.to_dict()

        # Retomada da Ponte: volta para WORKING e envia retry MCP com id novo + requestState ecoado
        task.state = "TASK_STATE_WORKING"
        tp_efetivo = traceparent or pausa.traceparent

        if escolha == "recusar":
            input_responses = {pausa.input_key: {"action": "decline"}}
        else:
            input_responses = {pausa.input_key: {"action": "accept", "content": {"sala": escolha}}}

        try:
            resultado_mcp = await self._mcp.chamar_tool(
                "reservar_sala",
                pausa.argumentos_originais,
                traceparent=tp_efetivo,
                input_responses=input_responses,
                request_state=pausa.request_state,
            )
        except ErroProtocoloMCP as exc:
            self._pausas_por_task.pop(task_id, None)
            self._finalizar_com_falha(task, exc.message)
            return task.to_dict()

        self._pausas_por_task.pop(task_id, None)

        if escolha == "recusar":
            self._finalizar_cancelada(task)
            return task.to_dict()

        self._aplicar_resultado_mcp(task, resultado_mcp, pausa.argumentos_originais, traceparent=tp_efetivo)
        return task.to_dict()

    def _aplicar_resultado_mcp(
        self,
        task: TaskRecord,
        resultado_mcp: dict[str, Any],
        argumentos: dict[str, str],
        *,
        traceparent: str | None,
    ) -> None:
        # PONTE (IDA): input_required do MCP -> TASK_STATE_INPUT_REQUIRED no A2A
        if resultado_mcp.get("resultType") == "input_required":
            request_state = resultado_mcp.get("requestState")
            input_requests = resultado_mcp.get("inputRequests") or {}
            if not isinstance(request_state, str) or not request_state:
                self._finalizar_com_falha(task, "Servidor MCP retornou input_required sem requestState")
                return
            try:
                input_key, alternativas = _extrair_alternativas_elicitation(input_requests)
            except ValueError as exc:
                self._finalizar_com_falha(task, str(exc))
                return

            self._pausas_por_task[task.id] = PausaMRTR(
                request_state=request_state,
                input_key=input_key,
                alternativas=alternativas,
                argumentos_originais=dict(argumentos),
                traceparent=traceparent,
            )
            linha_alternativas = f"alternativas: {', '.join(alternativas)}"
            msg = _mensagem_agente(linha_alternativas, task.id, task.context_id)
            task.state = "TASK_STATE_INPUT_REQUIRED"
            task.status_message = msg
            task.history.append(msg)
            return

        # Erro de execucao da tool (isError: true) -> TASK_STATE_FAILED com mensagem exata
        if resultado_mcp.get("isError") is True:
            mensagem_erro = _texto_de_content_mcp(resultado_mcp) or "Erro ao executar tool no servidor MCP"
            self._finalizar_com_falha(task, mensagem_erro)
            return

        dados = resultado_mcp.get("structuredContent") or {}
        if dados.get("reservado") is False:
            self._finalizar_cancelada(task)
            return

        payload_reserva = {
            "reserva": dados.get("reserva"),
            "sala": dados.get("sala"),
            "inicio": dados.get("inicio"),
            "fim": dados.get("fim"),
            "responsavel": dados.get("responsavel"),
            "politica": self._mcp.versao_politica,
        }
        artifact = {
            "artifactId": _novo_id("art"),
            "name": "reserva",
            "parts": [{"text": json.dumps(payload_reserva, ensure_ascii=False)}],
        }
        task.artifacts = [artifact]
        texto_ok = f"Reserva {payload_reserva['reserva']} confirmada na {payload_reserva['sala']}."
        msg = _mensagem_agente(texto_ok, task.id, task.context_id)
        task.state = "TASK_STATE_COMPLETED"
        task.status_message = msg
        task.history.append(msg)

    def _finalizar_com_falha(self, task: TaskRecord, motivo: str) -> None:
        msg = _mensagem_agente(motivo, task.id, task.context_id)
        task.state = "TASK_STATE_FAILED"
        task.status_message = msg
        task.history.append(msg)

    def _finalizar_cancelada(self, task: TaskRecord) -> None:
        msg = _mensagem_agente("Reserva cancelada por recusa das alternativas.", task.id, task.context_id)
        task.state = "TASK_STATE_CANCELED"
        task.status_message = msg
        task.history.append(msg)
