"""Restauração dos dados do condomínio (comando ``aurora-restaurar``).

Volta reservas e visitantes ao estado dos arquivos oficiais em ``dados/``.
Este comando também apaga as sessões e eventos do ADK: a restauração devolve
o condomínio ao estado inicial, e conversas antigas referenciando dados que
não existem mais não têm valor de teste.

Execute com a API parada (o banco de sessões não pode estar aberto).
"""

from __future__ import annotations

from aurora.config import ARQUIVO_SESSOES, PASTA_ESTADO
from aurora.repositorio import repositorio


def restaurar() -> None:
    PASTA_ESTADO.mkdir(parents=True, exist_ok=True)

    contagens = repositorio().restaurar()

    # Sessões e eventos do ADK também voltam ao zero.
    for arquivo in (
        ARQUIVO_SESSOES,
        ARQUIVO_SESSOES.with_name(ARQUIVO_SESSOES.name + "-wal"),
        ARQUIVO_SESSOES.with_name(ARQUIVO_SESSOES.name + "-shm"),
    ):
        if arquivo.exists():
            arquivo.unlink()

    print(
        "Dados restaurados a partir de dados/: "
        f"{contagens['reservas']} reservas e {contagens['visitantes']} "
        "visitantes. Sessões apagadas."
    )


def main() -> None:
    restaurar()


if __name__ == "__main__":  # pragma: no cover
    main()
