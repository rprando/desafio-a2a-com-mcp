"""Regras de dominio e armazenamento em memoria do servidor MCP de salas."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

FUSO_SAO_PAULO = timezone(timedelta(hours=-3))
HORA_ABERTURA = time(8, 0, 0)
HORA_FECHAMENTO = time(20, 0, 0)
DURACAO_MAXIMA = timedelta(hours=2)

ERRO_JANELA = "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"
ERRO_DURACAO = "Duracao acima do limite: a politica permite no maximo 2 horas"
ERRO_INTERVALO = "Intervalo invalido: fim deve ser posterior a inicio"
ERRO_SEM_ALTERNATIVA = "Sem alternativas disponiveis no intervalo"


class ErroDominio(Exception):
    """Erro de regra de negocio que vira isError: true na resposta da tool."""


@dataclass(frozen=True)
class Sala:
    id: str
    nome: str
    capacidade: int
    recursos: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "nome": self.nome,
            "capacidade": self.capacidade,
            "recursos": list(self.recursos),
        }


@dataclass(frozen=True)
class Reserva:
    id: str
    sala: str
    inicio: str
    fim: str
    responsavel: str


def _parse_iso(valor: str) -> datetime:
    try:
        dt = datetime.fromisoformat(valor)
    except ValueError as exc:
        raise ErroDominio(ERRO_INTERVALO) from exc
    if dt.tzinfo is None:
        return dt.replace(tzinfo=FUSO_SAO_PAULO)
    return dt.astimezone(FUSO_SAO_PAULO)


def _extrair_versao_politica(texto: str) -> str:
    for linha in texto.splitlines():
        linha = linha.strip()
        if not linha:
            continue
        match = re.match(r"^versao:\s*(.+)$", linha, flags=re.IGNORECASE)
        if match:
            return match.group(1).strip()
        break
    raise RuntimeError("Nao foi possivel extrair a versao da primeira linha de dados/politica-de-uso.md")


def _sobrepoe(a_inicio: datetime, a_fim: datetime, b_inicio: datetime, b_fim: datetime) -> bool:
    return a_inicio < b_fim and b_inicio < a_fim


class RepositorioSalas:
    """Mantem salas, politica e reservas em memoria carregadas dos arquivos do starter."""

    def __init__(self, diretorio_dados: Path) -> None:
        self._diretorio_dados = diretorio_dados

        salas_raw = json.loads((diretorio_dados / "salas.json").read_text(encoding="utf-8"))
        self._salas: list[Sala] = [
            Sala(
                id=item["id"],
                nome=item["nome"],
                capacidade=int(item["capacidade"]),
                recursos=list(item["recursos"]),
            )
            for item in salas_raw
        ]
        self._salas_por_id: dict[str, Sala] = {s.id: s for s in self._salas}

        reservas_raw = json.loads((diretorio_dados / "reservas.json").read_text(encoding="utf-8"))
        self._reservas: list[Reserva] = [
            Reserva(
                id=item["id"],
                sala=item["sala"],
                inicio=item["inicio"],
                fim=item["fim"],
                responsavel=item["responsavel"],
            )
            for item in reservas_raw
        ]
        self._proximo_numero = self._calcular_proximo_numero()

        self._politica_texto = (diretorio_dados / "politica-de-uso.md").read_text(encoding="utf-8")
        self._versao_politica = _extrair_versao_politica(self._politica_texto)

    def _calcular_proximo_numero(self) -> int:
        maior = 0
        for r in self._reservas:
            match = re.search(r"(\d+)$", r.id)
            if match:
                maior = max(maior, int(match.group(1)))
        return maior + 1

    @property
    def politica_texto(self) -> str:
        return self._politica_texto

    @property
    def versao_politica(self) -> str:
        return self._versao_politica

    def listar_salas(self) -> list[Sala]:
        return list(self._salas)

    def obter_sala(self, sala_id: str) -> Sala:
        sala = self._salas_por_id.get(sala_id)
        if sala is None:
            raise ErroDominio(f"Sala inexistente: {sala_id}")
        return sala

    def validar_pedido(self, sala_id: str, inicio: str, fim: str) -> tuple[Sala, datetime, datetime]:
        sala = self.obter_sala(sala_id)
        dt_inicio = _parse_iso(inicio)
        dt_fim = _parse_iso(fim)

        if dt_fim <= dt_inicio:
            raise ErroDominio(ERRO_INTERVALO)

        if (
            dt_inicio.date() != dt_fim.date()
            or dt_inicio.time() < HORA_ABERTURA
            or dt_inicio.time() > HORA_FECHAMENTO
            or dt_fim.time() < HORA_ABERTURA
            or dt_fim.time() > HORA_FECHAMENTO
        ):
            raise ErroDominio(ERRO_JANELA)

        if (dt_fim - dt_inicio) > DURACAO_MAXIMA:
            raise ErroDominio(ERRO_DURACAO)

        return sala, dt_inicio, dt_fim

    def consultar_conflitos(self, sala_id: str, inicio: str, fim: str) -> list[Reserva]:
        _, dt_inicio, dt_fim = self.validar_pedido(sala_id, inicio, fim)
        conflitos: list[Reserva] = []
        for reserva in self._reservas:
            if reserva.sala != sala_id:
                continue
            r_inicio = _parse_iso(reserva.inicio)
            r_fim = _parse_iso(reserva.fim)
            if _sobrepoe(dt_inicio, dt_fim, r_inicio, r_fim):
                conflitos.append(reserva)
        return conflitos

    def calcular_alternativas(self, sala_id: str, inicio: str, fim: str) -> list[str]:
        sala_pedida, dt_inicio, dt_fim = self.validar_pedido(sala_id, inicio, fim)
        candidatas: list[Sala] = []
        for candidata in self._salas:
            if candidata.id == sala_pedida.id:
                continue
            if candidata.capacidade < sala_pedida.capacidade:
                continue
            ocupada = any(
                r.sala == candidata.id and _sobrepoe(dt_inicio, dt_fim, _parse_iso(r.inicio), _parse_iso(r.fim))
                for r in self._reservas
            )
            if not ocupada:
                candidatas.append(candidata)

        candidatas.sort(key=lambda s: (s.capacidade, s.id))
        return [s.id for s in candidatas[:3]]

    def criar_reserva(self, sala_id: str, inicio: str, fim: str, responsavel: str) -> Reserva:
        self.validar_pedido(sala_id, inicio, fim)
        if self.consultar_conflitos(sala_id, inicio, fim):
            raise ErroDominio(ERRO_SEM_ALTERNATIVA)
        novo_id = f"res-{self._proximo_numero:04d}"
        self._proximo_numero += 1
        reserva = Reserva(
            id=novo_id,
            sala=sala_id,
            inicio=inicio,
            fim=fim,
            responsavel=responsavel,
        )
        self._reservas.append(reserva)
        return reserva
