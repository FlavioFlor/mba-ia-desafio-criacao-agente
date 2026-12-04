"""Busca no regulamento interno: consulta pontual, nunca o texto inteiro.

Garantia 4: o regulamento é longo e não entra no histórico da sessão nem nas
instruções de agente algum. A tool ``consultar_regulamento`` recebe a dúvida do
morador e devolve apenas os artigos que pontuam na consulta. O capítulo inteiro
nunca é devolvido, e capítulos de outros assuntos não pontuam — logo também
não chegam aos eventos da sessão.
"""

from __future__ import annotations

import re
from collections import Counter
from functools import lru_cache
from typing import Any

from aurora.config import PASTA_DADOS

_PADRAO_CAPITULO = re.compile(r"^##\s+(.+)$")
_PADRAO_ARTIGO = re.compile(r"^\*\*(Art\.\s*\d+[º.]?)\*\*", re.IGNORECASE)

# Palavras muito comuns, que não ajudam a identificar o assunto da consulta.
_STOPWORDS = frozenset(
    """
    a as o os um uma uns umas de do da dos das em no na nos nas por para pelo pela
    pelos pelas com sem sobre entre ate até e ou que qual quais quando onde como
    porque pois se ja já nao não sim mais menos muito pouco eu voce você vc me
    te lhe nos vos eles elas eu sou esta está estão estar ser estar tem ter ha há
    pode podem posso podia deve devem deveria serao serão foi era sera será ao aos
    das dos das its the of to and or is are be been in on at for with about my
    """.split()
)


def _sem_acentos(texto: str) -> str:
    import unicodedata

    return "".join(
        caractere
        for caractere in unicodedata.normalize("NFD", texto)
        if unicodedata.category(caractere) != "Mn"
    )


def _tokens(texto: str) -> list[str]:
    """Tokens significativos: minúsculos, sem acento, sem stopwords/plural."""
    palavras = re.findall(r"[a-zA-Z0-9]+", _sem_acentos(texto.lower()))
    tokens: list[str] = []
    for palavra in palavras:
        if len(palavra) <= 3 or palavra in _STOPWORDS:
            continue
        if len(palavra) > 5 and palavra.endswith("s"):
            palavra = palavra[:-1]
        tokens.append(palavra)
    return tokens


# Sinônimos que o regulamento não usa literalmente, mas que o morador escreve.
_SINONIMOS = {
    "barulho": "ruido",
    "ruidos": "ruido",
    "algazarras": "ruido",
    "cachorro": "animal",
    "cachorros": "animal",
    "gato": "animal",
    "gatos": "animal",
    "cao": "animal",
    "caes": "animal",
    "pet": "animal",
    "pets": "animal",
    "horario": "hora",
    "horarios": "hora",
    "encerramento": "fechamento",
    "aberto": "funciona",
    "abertura": "funciona",
    "festinha": "festa",
    "churrasco": "churrasqueira",
    "convidar": "convidado",
}


@lru_cache(maxsize=1)
def _artigos() -> list[dict[str, str]]:
    """Regulamento fatiado em artigos, cada um com seu capítulo."""
    caminho = PASTA_DADOS / "regulamento.md"
    artigos: list[dict[str, str]] = []
    capitulo = ""
    atual: dict[str, str] | None = None
    linhas_texto: list[str] = []

    def fechar_artigo() -> None:
        nonlocal atual
        if atual is not None:
            atual["texto"] = "\n".join(linhas_texto).strip()
            atual = None

    with caminho.open(encoding="utf-8") as arquivo:
        for linha in arquivo:
            linha = linha.rstrip("\n")
            if (encaixe := _PADRAO_CAPITULO.match(linha)):
                fechar_artigo()
                capitulo = encaixe.group(1).strip()
                continue
            if (encaixe := _PADRAO_ARTIGO.match(linha)):
                fechar_artigo()
                atual = {"capitulo": capitulo, "artigo": encaixe.group(1)}
                artigos.append(atual)
                linhas_texto = []
                resto = linha[encaixe.end() :].strip()
                if resto:
                    linhas_texto.append(resto)
                continue
            if atual is not None:
                linhas_texto.append(linha)
        fechar_artigo()
    return artigos


def consultar_regulamento_texto(consulta: str, limite: int = 6) -> list[dict[str, Any]]:
    """Os artigos mais relevantes para a consulta, com capítulo e texto.

    A pontuação usa apenas interseção de termos entre a consulta e cada
    artigo; artigos de assuntos outros não compartilham termos e ficam de
    fora. O texto de cada artigo é limitado para manter a resposta enxuta.
    """
    termos = set(_tokens(consulta))
    if not termos:
        return []
    resultados: list[tuple[int, int, int, dict[str, Any]]] = []
    for indice, artigo in enumerate(_artigos()):
        contagem = Counter(_tokens(f"{artigo['artigo']} {artigo['texto']}"))
        distintos = sum(1 for termo in termos if contagem.get(termo))
        if distintos == 0:
            continue
        ocorrencias = sum(contagem.get(termo, 0) for termo in termos)
        resultados.append(
            (-distintos, -ocorrencias, indice, dict(artigo))
        )
    resultados.sort(key=lambda item: item[:3])
    saida = []
    for _, _, _, artigo in resultados[:limite]:
        texto = artigo["texto"]
        if len(texto) > 1500:
            texto = texto[:1500].rsplit(" ", 1)[0] + " [...]"
        saida.append(
            {
                "capitulo": artigo["capitulo"],
                "artigo": artigo["artigo"],
                "texto": texto,
            }
        )
    return saida
