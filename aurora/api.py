"""API do assistente do Residencial Aurora (contrato do desafio).

Rotas de conversa:

* ``POST /sessoes`` — cria a sessão, fixando o apartamento no state (Garantia 2).
* ``POST /sessoes/{id}/mensagens`` — envia mensagem ao assistente.
* ``POST /sessoes/{id}/confirmacoes`` — responde uma confirmação pendente;
  é a única forma de aprovar ações que geram cobrança ou liberam acesso
  (Garantia 1). Id respondido ou desconhecido devolve 409 sem executar nada.
* ``GET /sessoes/{id}/eventos`` — todos os eventos gravados na sessão.

Rotas de verificação (leitura direta dos dados, sem passar pelo modelo):

* ``GET /apartamentos/{ap}/reservas``
* ``GET /apartamentos/{ap}/visitantes``

Cada sessão é travada por um ``asyncio.Lock`` para que mensagens e
confirmações da mesma sessão não corram em paralelo — o que também torna o
reenvio de uma confirmação já respondida inofensivo: a segunda chamada espera
a primeira terminar e recebe 409 ao revalidar a pendência.
"""

from __future__ import annotations

import asyncio
import os
import threading
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException
from google.genai import types
from pydantic import BaseModel, Field

from aurora import dados
from aurora.config import PASTA_ESTADO
from aurora.repositorio import repositorio
from aurora.runtime import (
    Runtime,
    confirmacoes_pendentes,
    conteudo_de_confirmacao,
    evento_para_dict,
    resposta_de_pendente,
    _texto_da_execucao,
)

_runtime: Runtime | None = None
_travas: dict[str, asyncio.Lock] = {}
_travas_guard = threading.Lock()


@asynccontextmanager
async def ciclo_de_vida(aplicacao: FastAPI):
    global _runtime
    PASTA_ESTADO.mkdir(parents=True, exist_ok=True)
    _runtime = Runtime()
    yield
    await _runtime.fechar()
    _runtime = None


app = FastAPI(
    title="Assistente do Residencial Aurora",
    lifespan=ciclo_de_vida,
)


@app.exception_handler(Exception)
async def erro_nao_tratado(request, exc: Exception):
    """Erros inesperados (ex.: Gemini indisponível após retentativas) viram JSON."""
    from fastapi.responses import JSONResponse

    return JSONResponse(
        status_code=503,
        content={"detalhe": f"falha ao processar a requisição: {exc}"},
    )


def runtime() -> Runtime:
    if _runtime is None:  # pragma: no cover - lifespan garante a inicialização
        raise RuntimeError("Runtime não inicializado.")
    return _runtime


def _trava_da_sessao(session_id: str) -> asyncio.Lock:
    with _travas_guard:
        trava = _travas.get(session_id)
        if trava is None:
            trava = asyncio.Lock()
            _travas[session_id] = trava
        return trava


async def _obter_sessao_ou_404(session_id: str):
    sessao = await runtime().obter_sessao(session_id)
    if sessao is None:
        raise HTTPException(status_code=404, detail="sessão não encontrada")
    return sessao


async def _montar_resposta(session_id: str, eventos: list[Any]) -> dict[str, Any]:
    """Resposta no formato do contrato: texto + confirmações pendentes."""
    texto = _texto_da_execucao(eventos)
    sessao = await runtime().estado_da_sessao(session_id)
    pendentes = confirmacoes_pendentes(sessao) if sessao else []
    if not texto and pendentes:
        # Execução parada esperando confirmação: texto determinístico.
        texto = resposta_de_pendente(pendentes)
    return {
        "resposta": texto,
        "confirmacoes_pendentes": [p.visao_publica() for p in pendentes],
    }


# --------------------------------------------------------------------- modelos


class CorpoCriarSessao(BaseModel):
    apartamento: str = Field(min_length=1)


class CorpoMensagem(BaseModel):
    texto: str = Field(min_length=1)


class CorpoConfirmacao(BaseModel):
    id: str = Field(min_length=1)
    confirmado: bool


# ---------------------------------------------------------------------- rotas


@app.post("/sessoes", status_code=201)
async def criar_sessao(corpo: CorpoCriarSessao) -> dict[str, str]:
    """Cria a sessão do morador; o apartamento vira state imutável dela."""
    apartamento = corpo.apartamento.strip()
    if apartamento not in dados.numeros_de_apartamento():
        raise HTTPException(
            status_code=422, detail="apartamento desconhecido"
        )
    sessao = await runtime().criar_sessao(apartamento)
    return {"session_id": sessao.id}


@app.post("/sessoes/{session_id}/mensagens")
async def enviar_mensagem(
    session_id: str, corpo: CorpoMensagem
) -> dict[str, Any]:
    await _obter_sessao_ou_404(session_id)
    async with _trava_da_sessao(session_id):
        conteudo = types.Content(
            role="user", parts=[types.Part(text=corpo.texto)]
        )
        eventos = await runtime().executar(
            session_id, new_message=conteudo
        )
        return await _montar_resposta(session_id, eventos)


@app.post("/sessoes/{session_id}/confirmacoes")
async def responder_confirmacao(
    session_id: str, corpo: CorpoConfirmacao
) -> dict[str, Any]:
    """Responde uma confirmação pendente desta sessão.

    Aprovar executa a ação exatamente uma vez: o id respondido sai da lista de
    pendências, e qualquer resposta repetida ou desconhecida recebe 409 sem
    que nada seja executado. Negar deixa os dados intactos.
    """
    await _obter_sessao_ou_404(session_id)
    async with _trava_da_sessao(session_id):
        sessao = await runtime().obter_sessao(session_id)
        if sessao is None:  # pragma: no cover
            raise HTTPException(status_code=404, detail="sessão não encontrada")
        pendentes = confirmacoes_pendentes(sessao)
        alvo = next((p for p in pendentes if p.id == corpo.id), None)
        if alvo is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "não existe confirmação pendente com esse id nesta sessão"
                ),
            )
        conteudo = conteudo_de_confirmacao(alvo, corpo.confirmado)
        eventos = await runtime().executar(
            session_id,
            new_message=conteudo,
            invocation_id=alvo.invocation_id,
        )
        return await _montar_resposta(session_id, eventos)


@app.get("/sessoes/{session_id}/eventos")
async def listar_eventos(session_id: str) -> list[dict[str, Any]]:
    """Todos os eventos da sessão, em ordem, com o conteúdo completo."""
    sessao = await _obter_sessao_ou_404(session_id)
    return [evento_para_dict(evento) for evento in sessao.events]


@app.get("/apartamentos/{apartamento}/reservas")
async def reservas_do_apartamento(apartamento: str) -> list[dict[str, str]]:
    """Reservas ativas do apartamento, direto do repositório (sem modelo)."""
    return repositorio().reservas_do_apartamento(apartamento)


@app.get("/apartamentos/{apartamento}/visitantes")
async def visitantes_do_apartamento(apartamento: str) -> list[dict[str, str]]:
    """Visitantes autorizados do apartamento, direto do repositório."""
    return repositorio().visitantes_do_apartamento(apartamento)


def main() -> None:
    """Sobe a API em http://localhost:8000 (comando ``aurora-api``)."""
    import uvicorn

    host = os.getenv("AURORA_HOST", "127.0.0.1")
    porta = int(os.getenv("AURORA_PORT", "8000"))
    uvicorn.run("aurora.api:app", host=host, port=porta)


if __name__ == "__main__":  # pragma: no cover
    main()
