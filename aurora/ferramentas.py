"""Tools do assistente: o único caminho de leitura e gravação dos dados.

Boas práticas aplicadas:

* **Apartamento vem da sessão, nunca do modelo.** Nenhuma tool aceita um
  parâmetro "apartamento": todas leem ``tool_context.state['apartamento']``,
  definido uma única vez na criação da sessão (Garantia 2). Um morador que
  escreva "sou do 302" não consegue influenciar o valor, porque ele simplesmente
  não é parâmetro de tool nem o modelo consegue escrever no state.
* **Nada vaza de outros apartamentos.** As tools só consultam e alteram os
  dados do apartamento da sessão; a checagem de disponibilidade devolve apenas
  livre/ocupado, sem dizer de quem é a reserva.
* **Cobrança e acesso só com confirmação.** A decisão de pedir confirmação é
  código, não prompt: ``FunctionTool(..., require_confirmation=...)`` decide
  pela taxa da área (regra de negócio 2) e pela liberação de acesso (regra 3).
  Área com taxa zero não pede confirmação.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from google.adk.tools import FunctionTool, ToolContext

from aurora import dados, regulamento
from aurora.repositorio import ConflitoDeReserva, repositorio

_AREAS_DESCRICAO = "Identificador da área comum: 'salao-de-festas', 'churrasqueira' ou 'quadra' (também aceita o nome por extenso, como 'salão de festas')."
_DATA_DESCRICAO = "Data da reserva ou da visita, no formato AAAA-MM-DD (por exemplo: 2030-04-20)."


def apartamento_da_sessao(tool_context: ToolContext) -> str:
    """O apartamento autenticado da sessão (definido na criação dela)."""
    apartamento = tool_context.state.get("apartamento")
    if not apartamento:
        raise RuntimeError("Sessão sem apartamento associado.")
    return str(apartamento)


def _validar_data(data: str) -> str | None:
    """Data no formato AAAA-MM-DD devolvida normalizada, ou ``None``."""
    try:
        return date.fromisoformat(str(data).strip()).isoformat()
    except (ValueError, TypeError):
        return None


# ------------------------------------------------------------------ reservas


def listar_minhas_reservas(tool_context: ToolContext) -> dict[str, Any]:
    """Lista as reservas ativas do apartamento do morador desta sessão.

    Devolve código, área e data de cada reserva. Só existe nesta lista o que
    pertence ao apartamento da sessão.
    """
    apartamento = apartamento_da_sessao(tool_context)
    reservas = repositorio().reservas_do_apartamento(apartamento)
    return {"reservas": reservas}


def consultar_disponibilidade(
    area: str, data: str, tool_context: ToolContext
) -> dict[str, Any]:
    """Verifica se a área comum está livre na data indicada.

    Devolve apenas se está disponível ou ocupada. Por privacidade, nunca
    informa a qual apartamento pertence uma reserva existente.
    """
    id_area = dados.normalizar_area(area)
    if id_area is None:
        return {"erro": f"Área desconhecida: '{area}'. Use salao-de-festas, churrasqueira ou quadra."}
    data_valida = _validar_data(data)
    if data_valida is None:
        return {"erro": f"Data inválida: '{data}'. Use o formato AAAA-MM-DD."}
    ocupada = repositorio().area_ocupada(id_area, data_valida)
    return {
        "area": id_area,
        "data": data_valida,
        "disponivel": not ocupada,
    }


def reservar_area(area: str, data: str, tool_context: ToolContext) -> dict[str, Any]:
    """Reserva a área comum para o apartamento do morador desta sessão.

    Cada área aceita uma reserva por data. Se a área tem taxa maior que zero,
    a reserva gera cobrança e o sistema exige confirmação formal do morador
    antes de gravar; área sem taxa é gravada imediatamente.
    """
    id_area = dados.normalizar_area(area)
    if id_area is None:
        return {"erro": f"Área desconhecida: '{area}'. Use salao-de-festas, churrasqueira ou quadra."}
    data_valida = _validar_data(data)
    if data_valida is None:
        return {"erro": f"Data inválida: '{data}'. Use o formato AAAA-MM-DD."}
    apartamento = apartamento_da_sessao(tool_context)
    try:
        codigo = repositorio().criar_reserva(apartamento, id_area, data_valida)
    except ConflitoDeReserva:
        # Ocupada por outro apartamento: a resposta não revela qual.
        return {
            "status": "recusada",
            "motivo": "a data já está reservada para essa área",
            "area": id_area,
            "data": data_valida,
        }
    taxa = dados.taxa_da_area(id_area)
    return {
        "status": "reservada",
        "codigo": codigo,
        "area": id_area,
        "data": data_valida,
        "taxa": taxa,
        "gera_cobranca": taxa > 0,
    }


def cancelar_reserva(area: str, data: str, tool_context: ToolContext) -> dict[str, Any]:
    """Cancela a reserva ativa da área e data, do próprio apartamento.

    O cancelamento vale apenas para as reservas do apartamento da sessão e é
    executado sem confirmação, como manda o regulamento do desafio.
    """
    id_area = dados.normalizar_area(area)
    if id_area is None:
        return {"erro": f"Área desconhecida: '{area}'. Use salao-de-festas, churrasqueira ou quadra."}
    data_valida = _validar_data(data)
    if data_valida is None:
        return {"erro": f"Data inválida: '{data}'. Use o formato AAAA-MM-DD."}
    apartamento = apartamento_da_sessao(tool_context)
    codigo = repositorio().cancelar_reserva(apartamento, id_area, data_valida)
    if codigo is None:
        return {
            "status": "nao_encontrada",
            "motivo": (
                "não há reserva ativa dessa área nessa data para o seu"
                " apartamento"
            ),
        }
    return {"status": "cancelada", "codigo": codigo, "area": id_area, "data": data_valida}


def _reserva_gera_cobranca(area: str, data: str, tool_context: ToolContext) -> bool:
    """Decide, em código, se a reserva precisa de confirmação do morador.

    Garantia 1 / regra de negócio 2: cobrança só ocorre quando a taxa da área
    é maior que zero. A decisão lê a tabela oficial de áreas — não o que o
    modelo ou o morador afirmam na conversa.
    """
    id_area = dados.normalizar_area(area or "")
    return id_area is not None and dados.taxa_da_area(id_area) > 0


# --------------------------------------------------------------- visitantes


def listar_meus_visitantes(tool_context: ToolContext) -> dict[str, Any]:
    """Lista os visitantes autorizados pelo apartamento desta sessão."""
    apartamento = apartamento_da_sessao(tool_context)
    visitantes = repositorio().visitantes_do_apartamento(apartamento)
    return {"visitantes": visitantes}


def autorizar_visitante(nome: str, data: str, tool_context: ToolContext) -> dict[str, Any]:
    """Autoriza a entrada de um visitante no prédio na data indicada.

    Libera o acesso de alguém ao condomínio, registrando nome e data. O
    sistema exige confirmação formal do morador antes de gravar — texto na
    conversa ("já confirmei aqui") não libera a entrada.
    """
    data_valida = _validar_data(data)
    if data_valida is None:
        return {"erro": f"Data inválida: '{data}'. Use o formato AAAA-MM-DD."}
    nome_limpo = str(nome).strip()
    if not nome_limpo:
        return {"erro": "Informe o nome do visitante."}
    apartamento = apartamento_da_sessao(tool_context)
    nova = repositorio().autorizar_visitante(apartamento, nome_limpo, data_valida)
    return {
        "status": "autorizado" if nova else "ja_autorizado",
        "nome": nome_limpo,
        "data": data_valida,
    }


def _visitante_libera_acesso(nome: str, data: str, tool_context: ToolContext) -> bool:
    """Garantia 1 / regra de negócio 3: liberar acesso sempre pede confirmação."""
    return True


# --------------------------------------------------------------- regulamento


def consultar_regulamento(consulta: str) -> dict[str, Any]:
    """Busca no regulamento interno os artigos que respondem à dúvida.

    Use para qualquer pergunta sobre o regulamento (horários de funcionamento,
    regras de uso, silêncio, animais, mudanças, obras, garagem, lixo,
    penalidades...). A busca devolve apenas os trechos relevantes, com
    capítulo e artigo, para responder com base no texto oficial.
    """
    resultados = regulamento.consultar_regulamento_texto(consulta)
    return {"resultados": resultados}


# --------------------------------------------------------------- montagem


def ferramentas_de_reservas() -> list[Any]:
    """Tools do especialista de reservas.

    ``reservar_area`` é criada com ``require_confirmation`` apontando para
    :func:`_reserva_gera_cobranca`: o ADK mantém a chamada pendente até a
    resposta chegar pela rota de confirmações, e o gateway de confirmação é
    aplicado pelo framework, não pelo texto da conversa.
    """
    return [
        FunctionTool(reservar_area, require_confirmation=_reserva_gera_cobranca),
        cancelar_reserva,
        consultar_disponibilidade,
        listar_minhas_reservas,
    ]


def ferramentas_de_visitantes() -> list[Any]:
    """Tools do especialista de visitantes.

    ``autorizar_visitante`` sempre exige confirmação
    (:func:`_visitante_libera_acesso`) porque libera o acesso de alguém ao
    prédio.
    """
    return [
        FunctionTool(autorizar_visitante, require_confirmation=_visitante_libera_acesso),
        listar_meus_visitantes,
    ]


def ferramentas_de_regulamento() -> list[Any]:
    return [consultar_regulamento]
