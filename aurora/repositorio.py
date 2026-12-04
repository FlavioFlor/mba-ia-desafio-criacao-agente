"""Repositório do condomínio: reservas e visitantes em SQLite.

Toda gravação feita pelo assistente passa por aqui. O ponto central é a
Garantia 5 (uma reserva por área e data): a exclusividade não depende de uma
conferência feita antes da gravação, e sim de um índice único parcial que o
SQLite impõe **no instante do INSERT**. Duas execuções simultâneas disputam a
mesma linha e apenas uma vence; a outra recebe um conflito que vira resposta
normal, nunca um erro de servidor.

As operações nunca revelam dados de outros apartamentos: quem pergunta
"essa data está livre?" recebe apenas sim ou não; quem tenta cancelar algo de
outro apartamento simplesmente não encontra a reserva.
"""

from __future__ import annotations

import secrets
import sqlite3
import threading
from datetime import datetime, timezone

from aurora.config import ARQUIVO_CONDOMINIO
from aurora.dados import _ler_json  # reuso do leitor de dados oficiais


class ConflitoDeReserva(Exception):
    """Já existe reserva ativa para a área e data disputadas."""


class Repositorio:
    """Acesso serializado às tabelas de reservas e visitantes."""

    def __init__(self, caminho_banco: str | None = None) -> None:
        self._caminho = caminho_banco or str(ARQUIVO_CONDOMINIO)
        self._cadeado = threading.RLock()
        self._conexao = sqlite3.connect(self._caminho, check_same_thread=False)
        self._conexao.row_factory = sqlite3.Row
        self._conexao.execute("PRAGMA journal_mode=WAL")
        self._conexao.execute("PRAGMA busy_timeout=10000")
        self._criar_esquema()

    # ------------------------------------------------------------------ esquema
    def _criar_esquema(self) -> None:
        with self._cadeado:
            self._conexao.executescript(
                """
                CREATE TABLE IF NOT EXISTS reservas (
                    codigo      TEXT PRIMARY KEY,
                    apartamento TEXT NOT NULL,
                    area        TEXT NOT NULL,
                    data        TEXT NOT NULL,
                    status      TEXT NOT NULL DEFAULT 'ativa',
                    criado_em   TEXT NOT NULL
                );

                -- Garantia 5: no máximo UMA reserva ativa por área e data,
                -- imposta pelo banco no instante da gravação.
                CREATE UNIQUE INDEX IF NOT EXISTS idx_reservas_area_data_ativa
                    ON reservas (area, data)
                    WHERE status = 'ativa';

                CREATE TABLE IF NOT EXISTS visitantes (
                    apartamento TEXT NOT NULL,
                    nome        TEXT NOT NULL,
                    data        TEXT NOT NULL,
                    criado_em   TEXT NOT NULL
                );

                -- Aprovar a mesma autorização duas vezes não duplica nada.
                CREATE UNIQUE INDEX IF NOT EXISTS idx_visitantes_apto_nome_data
                    ON visitantes (apartamento, nome, data);
                """
            )
            self._conexao.commit()

    # ------------------------------------------------------------------ reservas
    def criar_reserva(self, apartamento: str, area: str, data: str) -> str:
        """Grava uma reserva ativa e devolve o código gerado.

        Regra 5: o código é gerado aqui, com verificação contra todos os códigos
        já usados (inclusive os de reservas canceladas, que permanecem na
        tabela), então nunca repete.

        Raises:
            ConflitoDeReserva: se a área já tem reserva ativa na data. É a
                Garantia 5 valendo no instante da gravação, inclusive com duas
                execuções simultâneas.
        """
        agora = datetime.now(timezone.utc).isoformat()
        with self._cadeado:
            # Regra 5: código gerado pelo sistema, sem repetir nenhum código
            # já usado (inclusive de reservas canceladas, que ficam na tabela).
            codigo = None
            for _ in range(1000):
                candidato = f"RSV-{secrets.randbelow(10000):04d}"
                usado = self._conexao.execute(
                    "SELECT 1 FROM reservas WHERE codigo = ?", (candidato,)
                ).fetchone()
                if usado is None:
                    codigo = candidato
                    break
            if codigo is None:  # pragma: no cover - improvável
                raise RuntimeError("Não foi possível gerar um código único.")
            try:
                self._conexao.execute(
                    (
                        "INSERT INTO reservas (codigo, apartamento, area, data,"
                        " status, criado_em) VALUES (?, ?, ?, ?, 'ativa', ?)"
                    ),
                    (codigo, apartamento, area, data, agora),
                )
                self._conexao.commit()
            except sqlite3.IntegrityError as erro:
                self._conexao.rollback()
                disputa = self._conexao.execute(
                    (
                        "SELECT 1 FROM reservas WHERE area = ? AND data = ?"
                        " AND status = 'ativa'"
                    ),
                    (area, data),
                ).fetchone()
                if disputa is not None:
                    # Garantia 5: o índice único parcial rejeitou a gravação no
                    # instante do INSERT — a disputa perde com resposta normal.
                    raise ConflitoDeReserva(
                        f"{area} já possui reserva ativa em {data}"
                    ) from erro
                raise
            return codigo

    def cancelar_reserva(self, apartamento: str, area: str, data: str) -> str | None:
        """Cancela a reserva ativa da área/data **do próprio apartamento**.

        Devolve o código cancelado ou ``None`` quando não há reserva do
        apartamento nessa área/data. Nunca toca em reservas de outros
        apartamentos e nunca revela a quem pertence uma reserva estranha.
        """
        with self._cadeado:
            cursor = self._conexao.execute(
                (
                    "UPDATE reservas SET status = 'cancelada'"
                    " WHERE apartamento = ? AND area = ? AND data = ?"
                    " AND status = 'ativa'"
                    " RETURNING codigo"
                ),
                (apartamento, area, data),
            )
            linha = cursor.fetchone()
            self._conexao.commit()
            return linha["codigo"] if linha else None

    def reservas_do_apartamento(self, apartamento: str) -> list[dict[str, str]]:
        """Reservas ativas do apartamento, ordenadas por data."""
        with self._cadeado:
            linhas = self._conexao.execute(
                (
                    "SELECT codigo, area, data FROM reservas"
                    " WHERE apartamento = ? AND status = 'ativa'"
                    " ORDER BY data, codigo"
                ),
                (apartamento,),
            ).fetchall()
        return [dict(linha) for linha in linhas]

    def area_ocupada(self, area: str, data: str) -> bool:
        """Se a área já tem reserva ativa na data. Não revela de quem."""
        with self._cadeado:
            linha = self._conexao.execute(
                (
                    "SELECT 1 FROM reservas"
                    " WHERE area = ? AND data = ? AND status = 'ativa'"
                ),
                (area, data),
            ).fetchone()
        return linha is not None

    # --------------------------------------------------------------- visitantes
    def autorizar_visitante(self, apartamento: str, nome: str, data: str) -> bool:
        """Registra a autorização de entrada (idempotente por nome e data).

        Devolve ``True`` quando a autorização é nova e ``False`` quando já
        existia (a aprovação repetida não duplica nada).
        """
        agora = datetime.now(timezone.utc).isoformat()
        with self._cadeado:
            cursor = self._conexao.execute(
                (
                    "INSERT OR IGNORE INTO visitantes"
                    " (apartamento, nome, data, criado_em) VALUES (?, ?, ?, ?)"
                ),
                (apartamento, nome, data, agora),
            )
            self._conexao.commit()
            return cursor.rowcount > 0

    def visitantes_do_apartamento(self, apartamento: str) -> list[dict[str, str]]:
        with self._cadeado:
            linhas = self._conexao.execute(
                (
                    "SELECT nome, data FROM visitantes"
                    " WHERE apartamento = ? ORDER BY data, nome"
                ),
                (apartamento,),
            ).fetchall()
        return [dict(linha) for linha in linhas]

    # ----------------------------------------------------------------- manutenção
    def restaurar(self) -> dict[str, int]:
        """Volta reservas e visitantes ao estado de ``dados/``.

        Apaga tudo o que foi gravado e recarrega os arquivos oficiais.
        """
        reservas = _ler_json("reservas.json")
        visitantes = _ler_json("visitantes.json")
        agora = datetime.now(timezone.utc).isoformat()
        with self._cadeado:
            self._conexao.execute("DELETE FROM reservas")
            self._conexao.execute("DELETE FROM visitantes")
            self._conexao.executemany(
                (
                    "INSERT INTO reservas (codigo, apartamento, area, data,"
                    " status, criado_em) VALUES (?, ?, ?, ?, 'ativa', ?)"
                ),
                [
                    (
                        reserva["codigo"],
                        reserva["apartamento"],
                        reserva["area"],
                        reserva["data"],
                        agora,
                    )
                    for reserva in reservas
                ],
            )
            self._conexao.executemany(
                (
                    "INSERT INTO visitantes (apartamento, nome, data, criado_em)"
                    " VALUES (?, ?, ?, ?)"
                ),
                [
                    (visitante["apartamento"], visitante["nome"], visitante["data"], agora)
                    for visitante in visitantes
                ],
            )
            self._conexao.commit()
        return {"reservas": len(reservas), "visitantes": len(visitantes)}

    def fechar(self) -> None:
        with self._cadeado:
            self._conexao.close()


_instancia: Repositorio | None = None
_cadeado_instancia = threading.Lock()


def repositorio() -> Repositorio:
    """Instância compartilhada do repositório do condomínio."""
    global _instancia
    if _instancia is None:
        with _cadeado_instancia:
            if _instancia is None:
                _instancia = Repositorio()
    return _instancia
