"""Leitura dos dados oficiais do condomínio (pasta ``dados/``, somente leitura).

Nada aqui grava ou altera arquivo algum: ``dados/`` é o estado inicial imutável
do condomínio. As mudanças feitas pelo assistente vivem no repositório SQLite
(:mod:`aurora.repositorio`).
"""

from __future__ import annotations

import json
import re
import unicodedata
from functools import lru_cache
from typing import Any

from aurora.config import PASTA_DADOS


def _sem_acentos(texto: str) -> str:
    return "".join(
        caractere
        for caractere in unicodedata.normalize("NFD", texto)
        if unicodedata.category(caractere) != "Mn"
    )


def _chave(texto: str) -> str:
    """Normaliza um texto para comparação: minúsculo, sem acento e sem espaços."""
    return re.sub(r"[\s\-]+", "", _sem_acentos(texto.strip().lower()))


def _ler_json(nome: str) -> Any:
    with (PASTA_DADOS / nome).open(encoding="utf-8") as arquivo:
        return json.load(arquivo)


@lru_cache(maxsize=1)
def apartamentos() -> list[dict[str, str]]:
    """Apartamentos válidos, com ``numero`` e ``morador``."""
    return [dict(item) for item in _ler_json("apartamentos.json")]


@lru_cache(maxsize=1)
def numeros_de_apartamento() -> frozenset[str]:
    return frozenset(item["numero"] for item in apartamentos())


@lru_cache(maxsize=1)
def areas() -> list[dict[str, Any]]:
    """Áreas comuns, com ``id``, ``nome`` e ``taxa``."""
    return [dict(item) for item in _ler_json("areas.json")]


@lru_cache(maxsize=1)
def _indice_de_areas() -> dict[str, dict[str, Any]]:
    indice: dict[str, dict[str, Any]] = {}
    for area in areas():
        indice[_chave(area["id"])] = area
        indice[_chave(area["nome"])] = area
    return indice


def normalizar_area(valor: str) -> str | None:
    """Converte o que o modelo escreveu no ``id`` canônico da área.

    Aceita o id (``salao-de-festas``) ou o nome por extenso
    (``Salão de festas``), em qualquer caixa e com/sem acentos. Devolve
    ``None`` quando a área não existe.
    """
    if not isinstance(valor, str) or not valor.strip():
        return None
    area = _indice_de_areas().get(_chave(valor))
    return area["id"] if area else None


def area_por_id(id_area: str) -> dict[str, Any] | None:
    for area in areas():
        if area["id"] == id_area:
            return area
    return None


def taxa_da_area(id_area: str) -> float:
    """Taxa em reais da área; ``0`` significa área sem cobrança."""
    area = area_por_id(id_area)
    if area is None:
        raise ValueError(f"Área desconhecida: {id_area}")
    return float(area["taxa"] or 0)


def nome_da_area(id_area: str) -> str:
    area = area_por_id(id_area)
    return area["nome"] if area else id_area
