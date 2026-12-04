"""Modelo Gemini com retentativa em erro 429 (cota) e 5xx (sobrecarga).

O AI Studio impõe cotas por minuto que variam por modelo e por projeto — o
fluxo completo do desafio faz algumas dezenas de chamadas e, em conta sem
faturamento, é comum cruzar o limite. O Gemini também devolve 503
temporários em picos de demanda. O ADK não repete a chamada nesses casos: ele
só relança o erro. Este wrapper repete a chamada aguardando o atraso que o
próprio servidor informa ("Please retry in Xs") e aplica uma espera global
para 429, para que sessões concorrentes não se atropelem na retentativa.

A retentativa só ocorre quando nenhuma resposta foi entregue ainda: como os
agentes usam modo não-streaming, o erro acontece antes de qualquer yield e a
repetição não duplica conteúdo.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncGenerator

from google.adk.models import BaseLlm
from google.adk.models.google_llm import Gemini
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import errors as erros_genai

logger = logging.getLogger("aurora.modelos")

_PADRAO_ATRASO = re.compile(r"Please retry in ([\d.]+)s")

MAXIMO_TENTATIVAS = 6
ESPERA_PADRAO = 30.0

# Próximo instante (loop time) em que uma chamada ao modelo é permitida,
# compartilhado por todas as sessões do processo.
_proxima_chamada_permitida: float = 0.0
_cadeado: asyncio.Lock | None = None


def _cadeado_global() -> asyncio.Lock:
    global _cadeado
    if _cadeado is None:
        _cadeado = asyncio.Lock()
    return _cadeado


def _atraso_do_erro(erro: Exception) -> float | None:
    texto = str(erro)
    if (encaixe := _PADRAO_ATRASO.search(texto)):
        try:
            return float(encaixe.group(1))
        except ValueError:  # pragma: no cover
            return None
    return None


class GeminiComRetentativa(Gemini):
    """Conector Gemini do ADK com retentativa em 429 (cota) e 5xx (sobrecarga)."""

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        global _proxima_chamada_permitida
        for tentativa in range(1, MAXIMO_TENTATIVAS + 1):
            entregou = False
            try:
                async with _cadeado_global():
                    espera = _proxima_chamada_permitida - asyncio.get_running_loop().time()
                    if espera > 0:
                        logger.info(
                            "Aguardando %.1fs da espera global de cota.", espera
                        )
                        await asyncio.sleep(espera)
                async for resposta in super().generate_content_async(
                    llm_request, stream
                ):
                    entregou = True
                    yield resposta
                return
            except erros_genai.ClientError as erro:
                codigo = getattr(erro, "code", None)
                transitivo = codigo == 429 or (codigo or 0) >= 500
                if not transitivo or entregou:
                    raise
                if tentativa == MAXIMO_TENTATIVAS:
                    raise
                atraso = _atraso_do_erro(erro) or ESPERA_PADRAO * tentativa
                atraso = min(atraso, 120.0)
                logger.warning(
                    "Gemini devolveu %s (tentativa %d de %d): aguardando %.1fs"
                    " para repetir.",
                    codigo,
                    tentativa,
                    MAXIMO_TENTATIVAS,
                    atraso,
                )
                if codigo == 429:
                    async with _cadeado_global():
                        _proxima_chamada_permitida = (
                            asyncio.get_running_loop().time() + atraso
                        )
                await asyncio.sleep(atraso)
            except asyncio.CancelledError:  # pragma: no cover
                raise


def criar_modelo(nome: str | BaseLlm) -> BaseLlm:
    """Instancia o modelo dos agentes.

    Um ``BaseLlm`` pronto (usado pela simulação com modelo fako) passa
    direto; um nome de modelo vira um :class:`GeminiComRetentativa`.
    """
    if isinstance(nome, BaseLlm):
        return nome
    return GeminiComRetentativa(model=str(nome))
