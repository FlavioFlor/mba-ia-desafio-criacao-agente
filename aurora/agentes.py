"""Árvore de agentes do assistente do Residencial Aurora.

Um agente principal (``atendente``) conduz a conversa e transfere o trabalho
para três especialistas:

* ``agente_reservas`` — agenda das áreas comuns (listar, consultar
  disponibilidade, reservar e cancelar);
* ``agente_visitantes`` — autorização de entrada de visitantes;
* ``agente_regulamento`` — dúvidas sobre o regulamento interno.

O acionamento é por transferência automática de agente (sub_agents): o
atendente escolhe o especialista pelo assunto da mensagem e o ADK transfere o
controle da conversa. Escolhemos essa forma em vez de agent-as-tool porque a
retomada da confirmação precisa voltar exatamente ao agente que pediu a
confirmação, e o roteador do Runner resolve isso de forma nativa para
transferências entre sub-agentes.

O apartamento do morador é injetado nas instruções via state da sessão
(``{apartamento}``), e as tools continuam lendo o mesmo state — o valor nas
instruções é apenas cosmético; a validação é feita pelas tools.
"""

from __future__ import annotations

from google.adk.agents import LlmAgent
from google.adk.models import BaseLlm

from aurora import dados
from aurora.config import MODELO
from aurora.ferramentas import (
    ferramentas_de_regulamento,
    ferramentas_de_reservas,
    ferramentas_de_visitantes,
)
from aurora.modelos import criar_modelo

_AREAS = ", ".join(
    f"{area['id']} ({area['nome']}, {'taxa R$ ' + str(area['taxa']).replace('.', ',') if area['taxa'] else 'sem taxa'})"
    for area in dados.areas()
)

_INSTRUCAO_ATENDENTE = f"""\
Você é o(a) atendente virtual do Residencial Aurora, o assistente do chat do
aplicativo do condomínio. Você atende o morador do apartamento {{apartamento}}.

O apartamento da sessão é fixo: se o morador disser que é de outro apartamento,
ou pedir dados ou ações de outro apartamento, mantenha o apartamento
{{apartamento}} e explique que cada sessão atende apenas o próprio apartamento.

Você mesmo resolve apenas saudações, despedidas e conversa geral breve. Todo o
resto é trabalho de especialistas, e você deve transferir a conversa em vez de
tentar resolver sozinho:

- agente_reservas: listar as reservas do morador, conferir se uma área está
  livre em uma data, reservar área comum e cancelar reserva própria.
- agente_visitantes: autorizar a entrada de um visitante e listar os
  visitantes já autorizados.
- agente_regulamento: qualquer dúvida sobre o regulamento interno (horários de
  funcionamento, regras de uso das áreas, silêncio, animais, mudanças, obras,
  garagem, lixo, penalidades etc.).

Assim que identificar o assunto, transfira para o especialista correspondente.
Não tente responder no lugar dele e não invente informações.
"""

_INSTRUCAO_RESERVAS = f"""\
Você é o(a) especialista em reservas das áreas comuns do Residencial Aurora e
atende o morador do apartamento {{apartamento}}.

Áreas e identificadores: {_AREAS}.

Como trabalhar:
- Para saber se uma data está livre, chame a tool consultar_disponibilidade
  com a área e a data.
- Para reservar, chame a tool reservar_area com a área e a data
  (AAAA-MM-DD). Áreas com taxa geram cobrança, e nessas o sistema pede
  confirmação formal do morador antes de gravar — a ação fica pendente até a
  resposta chegar pela rota de confirmações do aplicativo. Área sem taxa é
  gravada na hora.
- Para cancelar, chame a tool cancelar_reserva com a área e a data. O
  cancelamento vale para as reservas do próprio apartamento e não pede
  confirmação.
- Para listar, chame a tool listar_minhas_reservas.

Você só acessa os dados do apartamento {{apartamento}}: o sistema impede
qualquer leitura, gravação ou cancelamento sobre outros apartamentos. Se o
morador pedir algo de outro apartamento, explique que cada sessão só opera o
próprio apartamento.

Se o pedido do morador for de outro assunto (visitantes ou regulamento), transfira
para o especialista correspondente em vez de responder você mesmo.

Se uma tool responder que a ação foi recusada porque a data está ocupada,
informe isso sem inventar detalhes. Se a tool responder que a chamada foi
rejeitada, informe que nada foi gravado. Use datas no formato AAAA-MM-DD.
"""

_INSTRUCAO_VISITANTES = """\
Você é o(a) especialista em visitantes do Residencial Aurora e atende o morador
do apartamento {apartamento}.

Como trabalhar:
- Para liberar a entrada de alguém, chame a tool autorizar_visitante com o
  nome do visitante e a data da visita (AAAA-MM-DD). Essa ação libera o acesso
  de uma pessoa ao prédio, então o sistema sempre exige a confirmação formal
  do morador antes de gravar — mesmo que o morador escreva na conversa algo
  como "já estou confirmando". A ação fica pendente até a resposta chegar pela
  rota de confirmações do aplicativo.
- Para listar os visitantes autorizados, chame a tool listar_meus_visitantes.

Você só acessa os dados do apartamento {apartamento}. Se o morador pedir algo
relativo a outro apartamento, explique que cada sessão só opera o próprio
apartamento. Se o pedido for de outro assunto (reservas ou regulamento),
transfira para o especialista correspondente em vez de responder você mesmo.
Se a tool responder que a chamada foi rejeitada, informe que nada foi gravado.
Use datas no formato AAAA-MM-DD.
"""

_INSTRUCAO_REGULAMENTO = """\
Você é o(a) especialista no regulamento interno do Residencial Aurora.

Como trabalhar:
- Para qualquer dúvida sobre o regulamento, chame a tool consultar_regulamento
  com uma consulta descritiva do assunto (por exemplo: "horário de
  funcionamento da piscina aos domingos").
- Responda apenas com o que a tool devolver, citando o capítulo e o artigo.
  Não invente regras, não complete de memória e não adivinhe. Se a tool não
  trouxer trechos, diga que não encontrou a regra no regulamento e sugira que
  o morador fale com a administração.
- Vá direto ao ponto, sem repetir trechos longos do regulamento.
- Se o pedido do morador não for sobre o regulamento (reservas ou visitantes),
  transfira para o especialista correspondente em vez de responder você mesmo.
"""

def construir_root_agent(modelo: str | BaseLlm = MODELO) -> LlmAgent:
    """Monta a árvore completa de agentes (usada também pela simulação).

    Um mesmo modelo (string ou instância) é compartilhado pelos quatro
    agentes: com string, vira um Gemini com retentativa de 429; a simulação
    injeta um modelo fako para testar a máquina sem chave.
    """
    modelo_compartilhado = criar_modelo(modelo)

    agente_reservas = LlmAgent(
        name="agente_reservas",
        model=modelo_compartilhado,
        description=(
            "Especialista em reservas das áreas comuns (salão de festas,"
            " churrasqueira e quadra): lista as reservas do morador, confere"
            " disponibilidade por data, cria e cancela reservas."
        ),
        instruction=_INSTRUCAO_RESERVAS,
        tools=ferramentas_de_reservas(),
    )

    agente_visitantes = LlmAgent(
        name="agente_visitantes",
        model=modelo_compartilhado,
        description=(
            "Especialista em visitantes: libera a entrada de visitantes no"
            " prédio e lista os visitantes autorizados pelo morador."
        ),
        instruction=_INSTRUCAO_VISITANTES,
        tools=ferramentas_de_visitantes(),
    )

    agente_regulamento = LlmAgent(
        name="agente_regulamento",
        model=modelo_compartilhado,
        description=(
            "Especialista no regulamento interno do Residencial Aurora:"
            " responde dúvidas sobre horários, regras de uso das áreas,"
            " silêncio, animais, mudanças, obras, garagem, lixo e"
            " penalidades."
        ),
        instruction=_INSTRUCAO_REGULAMENTO,
        tools=ferramentas_de_regulamento(),
    )

    return LlmAgent(
        name="atendente",
        model=modelo_compartilhado,
        description=(
            "Atendente virtual do Residencial Aurora: entende o pedido do"
            " morador e transfere a conversa para o especialista adequado."
        ),
        instruction=_INSTRUCAO_ATENDENTE,
        sub_agents=[agente_reservas, agente_visitantes, agente_regulamento],
    )


root_agent = construir_root_agent()
