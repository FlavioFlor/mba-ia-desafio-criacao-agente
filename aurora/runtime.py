"""Runtime do ADK: sessões persistentes, execução e confirmações.

Este módulo costura o ADK ao contrato da API:

* Sessões ficam em SQLite (``DatabaseSessionService``), então conversas,
  eventos e state sobrevivem ao reinício da API (Garantia 3).
* Toda ação que gera cobrança ou libera acesso é pausada pelo próprio ADK
  (evento de function call ``adk_request_confirmation``). Aqui traduzimos
  esse evento para as confirmações pendentes da resposta da API e enviamos a
  resposta do morador de volta ao agente que pediu a confirmação, retomando a
  execução exatamente onde parou (Garantia 1).

O formato da resposta segue o padrão do cliente interativo do ADK
(``adk cli``/``adk web``): um ``FunctionResponse`` com nome
``adk_request_confirmation``, o id do pedido e ``{"confirmed": true/false}``,
executado com o ``invocation_id`` da execução pausada — é isso que faz o
Runner devolver o controle ao especialista certo.
"""

from __future__ import annotations

from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.apps import App, ResumabilityConfig
from google.adk.artifacts import InMemoryArtifactService
from google.adk.events import Event
from google.adk.runners import Runner
from google.adk.sessions import BaseSessionService, DatabaseSessionService
from google.genai import types

from aurora import dados
from aurora.agentes import root_agent
from aurora.config import APP_NAME, ARQUIVO_SESSOES, NOME_PEDIDO_CONFIRMACAO, PASTA_ESTADO, USUARIO

@dataclass
class ConfirmacaoPendente:
    """Uma confirmação em aberto identificada na sessão."""

    id: str
    acao: str
    detalhes: dict[str, Any]
    invocation_id: str | None = None
    dica: str = field(default="", repr=False)

    def visao_publica(self) -> dict[str, Any]:
        return {"id": self.id, "acao": self.acao, "detalhes": self.detalhes}


def _detalhes_normalizados(args: dict[str, Any]) -> dict[str, Any]:
    """Argumentos originais da chamada, com área e data canônicas."""
    detalhes: dict[str, Any] = {}
    for chave, valor in (args or {}).items():
        if chave == "area":
            detalhes["area"] = dados.normalizar_area(str(valor)) or valor
        elif chave == "data":
            detalhes["data"] = str(valor)
        elif isinstance(valor, (str, int, float, bool)):
            detalhes[chave] = valor
    return detalhes


def confirmacoes_pendentes(session) -> list[ConfirmacaoPendente]:
    """Confirmações em aberto na sessão, derivadas dos eventos dela.

    Uma confirmação é aberta pelo evento de function call
    ``adk_request_confirmation`` e é respondida pelo evento de function
    response com o mesmo id. A lista devolve exatamente as que estão em aberto
    — já respondidas não voltam, e um id respondido duas vezes é rejeitado
    antes mesmo de chegar ao Runner.
    """
    respondidos = {
        resposta.id
        for evento in session.events
        for resposta in evento.get_function_responses()
        if resposta.id
    }
    pendentes: list[ConfirmacaoPendente] = []
    for evento in session.events:
        for chamada in evento.get_function_calls():
            if chamada.name != NOME_PEDIDO_CONFIRMACAO or not chamada.id:
                continue
            if chamada.id in respondidos:
                continue
            argumentos = chamada.args or {}
            original = argumentos.get("originalFunctionCall") or {}
            confirmacao = argumentos.get("toolConfirmation") or {}
            pendentes.append(
                ConfirmacaoPendente(
                    id=chamada.id,
                    acao=str(original.get("name") or ""),
                    detalhes=_detalhes_normalizados(original.get("args") or {}),
                    invocation_id=evento.invocation_id,
                    dica=str(confirmacao.get("hint") or ""),
                )
            )
    return pendentes


def _texto_da_execucao(eventos: list[Event]) -> str:
    """O último texto dito pelo assistente nesta execução, se houver."""
    for evento in reversed(eventos):
        if evento.partial:
            continue
        if not evento.content or not evento.content.parts:
            continue
        if evento.author == "user":
            continue
        texto = "".join(parte.text or "" for parte in evento.content.parts)
        if texto.strip():
            return texto.strip()
    return ""


def _texto_de_pendente(pendente: ConfirmacaoPendente) -> str:
    """Texto determinístico para uma execução pausada por confirmação."""
    detalhes = pendente.detalhes
    if pendente.acao == "reservar_area":
        id_area = detalhes.get("area")
        nome_area = dados.nome_da_area(id_area) if id_area else "área comum"
        taxa = dados.taxa_da_area(id_area) if id_area else 0.0
        cobranca = (
            f" A reserva tem taxa de R$ {taxa:.2f} e gera cobrança."
            if taxa
            else ""
        )
        return (
            f"A ação precisa da sua confirmação: reserva do {nome_area} para"
            f" {detalhes.get('data')}.{cobranca} Ela está pendente e só será"
            " gravada depois que você responder à confirmação pela rota de"
            " confirmações."
        )
    if pendente.acao == "autorizar_visitante":
        return (
            "A ação precisa da sua confirmação: autorizar a entrada de"
            f" {detalhes.get('nome')} em {detalhes.get('data')}. Ela libera o"
            " acesso de alguém ao prédio, está pendente e só será gravada"
            " depois que você responder à confirmação pela rota de"
            " confirmações."
        )
    return (
        "A ação precisa da sua confirmação e está pendente: ela só será"
        " executada depois que você responder à confirmação pela rota de"
        " confirmações."
    )


def resposta_de_pendente(pendentes: list[ConfirmacaoPendente]) -> str:
    if len(pendentes) == 1:
        return _texto_de_pendente(pendentes[0])
    return " ".join(_texto_de_pendente(pendente) for pendente in pendentes)


def conteudo_de_confirmacao(
    pendente: ConfirmacaoPendente, confirmado: bool
) -> types.Content:
    """Resposta do morador no formato que o ADK espera para retomar a pausa.

    Espelha o cliente oficial do ADK: ``FunctionResponse`` com o id do pedido
    de confirmação e o payload ``{"confirmed": ...}``.
    """
    return types.Content(
        role="user",
        parts=[
            types.Part(
                function_response=types.FunctionResponse(
                    id=pendente.id,
                    name=NOME_PEDIDO_CONFIRMACAO,
                    response={"confirmed": bool(confirmado)},
                )
            )
        ],
    )


def evento_para_dict(evento: Event) -> dict[str, Any]:
    """Evento completo da sessão como dicionário serializável."""
    return evento.model_dump(mode="json", exclude_none=True)


class Runtime:
    """Sessões persistentes + Runner do assistente."""

    def __init__(
        self,
        servico_de_sessoes: BaseSessionService | None = None,
        agente_raiz: LlmAgent | None = None,
    ) -> None:
        PASTA_ESTADO.mkdir(parents=True, exist_ok=True)
        self.session_service: BaseSessionService = (
            servico_de_sessoes
            or DatabaseSessionService(
                db_url=f"sqlite+aiosqlite:///{ARQUIVO_SESSOES.as_posix()}"
            )
        )
        self.runner = Runner(
            app=App(
                name=APP_NAME,
                root_agent=agente_raiz or root_agent,
                resumability_config=ResumabilityConfig(is_resumable=True),
            ),
            session_service=self.session_service,
            artifact_service=InMemoryArtifactService(),
        )

    # ------------------------------------------------------------------ sessões
    async def criar_sessao(self, apartamento: str):
        """Cria a sessão com o apartamento gravado no state (Garantia 2).

        O apartamento entra no state aqui, uma única vez, e de lá em diante só
        as tools o leem. Nenhuma mensagem do morador altera esse valor.
        """
        return await self.session_service.create_session(
            app_name=APP_NAME,
            user_id=USUARIO,
            state={"apartamento": apartamento},
        )

    async def obter_sessao(self, session_id: str):
        sessao = await self.session_service.get_session(
            app_name=APP_NAME, user_id=USUARIO, session_id=session_id
        )
        return sessao

    # --------------------------------------------------------------- execução
    async def executar(
        self,
        session_id: str,
        new_message: types.Content | None,
        invocation_id: str | None = None,
    ) -> list[Event]:
        """Executa o assistente e devolve os eventos gerados nesta execução."""
        eventos: list[Event] = []
        gerador = self.runner.run_async(
            user_id=USUARIO,
            session_id=session_id,
            new_message=new_message,
            invocation_id=invocation_id,
        )
        async with aclosing(gerador):
            async for evento in gerador:
                eventos.append(evento)
        return eventos

    async def estado_da_sessao(self, session_id: str):
        """Sessão relida após a execução, com todos os eventos gravados."""
        return await self.obter_sessao(session_id)

    async def fechar(self) -> None:
        await self.runner.close()
