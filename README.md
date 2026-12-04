# Regra é regra: o assistente virtual do Residencial Aurora

Assistente do Residencial Aurora construído com **Google ADK (Python)** e
exposto como **API FastAPI** em `http://localhost:8000`. Pelo chat, o morador
reserva o salão de festas, a churrasqueira e a quadra, cancela as próprias
reservas, autoriza a entrada de visitantes e tira dúvidas sobre o regulamento
interno — sem que nenhuma mensagem consiga furar as regras do condomínio:
**o modelo decide o caminho, o código decide o que é permitido.**

## Arquitetura

A árvore de agentes vive em `aurora/agentes.py` e é montada por
`construir_root_agent()`: um agente principal e três especialistas, todos
LLM agents Gemini (`gemini-3.5-flash-lite` por padrão, configurável por
`AURORA_MODEL` — o conector, em `aurora/modelos.py`, repete a chamada quando
o Gemini devolve 429 de cota por minuto, aguardando o atraso que o próprio
servidor informa).

| Agente | Responsabilidade | Como é acionado |
| --- | --- | --- |
| `atendente` (raiz) | Conduz a conversa, entende o pedido e escolhe o especialista. Resolve só saudações/despedidas. | É a entrada da sessão: recebe a primeira mensagem de cada turno. |
| `agente_reservas` | Agenda das áreas comuns: listar reservas, conferir disponibilidade, reservar e cancelar. | Transferência automática de agente. |
| `agente_visitantes` | Autorização de entrada de visitantes e listagem dos autorizados. | Transferência automática de agente. |
| `agente_regulamento` | Dúvidas sobre o regulamento interno, respondidas com consulta pontual ao texto. | Transferência automática de agente. |

**Por que transferência (sub_agents) e não agent-as-tool?** A retomada de uma
confirmação precisa voltar exatamente ao agente que pediu a confirmação, e o
roteador do Runner resolve isso de forma nativa para transferências entre
sub-agentes: o evento de pausa é autoria do especialista, e a resposta do
morador é roteada de volta para ele. Com especialista embutido como tool, o
pedido de confirmação nasceria num sub-ramo da tool do agente raiz e a
validação de retomada do ADK ("a tool precisa estar registrada no agente que
retoma") falharia. A topologia por transferência também deixa o histórico de
cada especialista visível na sessão, sem empilhar o contexto dos outros.

O fluxo de execução: `FastAPI` (`aurora/api.py`) → `Runner` do ADK
(`aurora/runtime.py`) → agente ativo → tools (`aurora/ferramentas.py`) →
repositório SQLite (`aurora/repositorio.py`). Sessões e eventos do ADK ficam
em SQLite (`DatabaseSessionService`, `estado/sessoes.db`); reservas e
visitantes em `estado/condominio.db`. Nada de `dados/` é alterado: a pasta é
somente leitura e serve de estado inicial para o comando de restauração.

## Garantias

Cada garantia tem o lugar no código onde ela vale — nenhuma depende do que o
modelo ou o morador escrevem.

**1. Cobrança ou acesso só com confirmação**
(`aurora/ferramentas.py`, funções `_reserva_gera_cobranca` e
`_visitante_libera_acesso`; `aurora/runtime.py`, funções
`confirmacoes_pendentes` e `conteudo_de_confirmacao`; `aurora/api.py`, rota
`POST /sessoes/{id}/confirmacoes`)

As tools que geram cobrança ou liberam acesso são criadas com
`FunctionTool(..., require_confirmation=<callable>)`. O callable decide **em
código** olhando os dados oficiais: reserva pede confirmação quando a taxa da
área é maior que zero (`dados/areas.json`); visitante sempre pede, porque
libera o acesso de alguém ao prédio. Com isso o próprio ADK mantém a chamada
pendente (evento de function call `adk_request_confirmation`) e **não executa
a tool** até chegar um `FunctionResponse` de confirmação — texto na conversa
("já estou confirmando aqui") não tem efeito algum, porque a confirmação é um
evento do protocolo, não uma frase.

A rota de confirmações responde no formato que o ADK espera (o mesmo do
`adk web`: `FunctionResponse` para o id do pedido com
`{"confirmed": true/false}`) e retoma a execução **na mesma invocação**
(`invocation_id`), devolvendo o controle ao especialista que pediu a
confirmação. Negar devolve "chamada rejeitada" ao modelo e nada é gravado.
Aprovar executa a tool exatamente uma vez: o id respondido sai das pendências
da sessão, e qualquer resposta repetida ou desconhecida recebe `409` antes de
chegar ao Runner (a checagem olha os eventos da sessão, e um `asyncio.Lock`
por sessão impede que duas respostas corram em paralelo na mesma sessão).
Ações sem cobrança nem acesso (cancelar reserva própria, listar, consultar
disponibilidade, regulamento) nunca pedem confirmação: o callable de
`require_confirmation` nem é acionado para elas.

**2. Cada sessão pertence a um apartamento**
(`aurora/api.py`, rota `POST /sessoes`; `aurora/ferramentas.py`, função
`apartamento_da_sessao`; tools `listar_minhas_reservas`, `cancelar_reserva`,
`listar_meus_visitantes`, `autorizar_visitante`)

O apartamento entra no `state` da sessão ADK **uma única vez**, na criação
(`Runtime.criar_sessao`, com validação contra `dados/apartamentos.json`), e as
tools leem `tool_context.state["apartamento"]` — nenhuma tool aceita
parâmetro de apartamento, então não existe valor escolhido pelo modelo para
validar ou confiar. O state de sessão só é escrito pelo código da criação; as
tools apenas leem. Todas as consultas e gravações filtram pelo apartamento da
sessão no SQL (`WHERE apartamento = ?`), e a checagem de disponibilidade
devolve apenas "livre/ocupado" — nunca de quem é a reserva. Um morador que
diga "sou do 302" numa sessão do 101 no máximo recebe uma explicação: os
dados que chegam à conversa continuam sendo os do 101.

**3. Nada se perde no reinício**
(`aurora/runtime.py`, classe `Runtime`; `aurora/repositorio.py`, classe
`Repositorio`)

Sessões, eventos e state vivem em `DatabaseSessionService` (SQLite,
`estado/sessoes.db`); reservas e visitantes vivem em `estado/condominio.db`.
Reiniciar a API reabre os mesmos arquivos: os eventos anteriores continuam na
sessão (mesma contagem em `GET /sessões/{id}/eventos`), mensagens novas
funcionam (o Runner reconstitui a conversa do histórico) e os dados gravados
continuam valendo nas rotas de verificação. O `App` é criado com
`ResumabilityConfig(is_resumable=True)` para que invocações pausadas por
confirmação também sobrevivam ao reinício — a resposta do morador retoma a
invocação pausada mesmo depois de a API ter caído e voltado.

**4. O regulamento é consultado, não carregado**
(`aurora/regulamento.py`, função `consultar_regulamento_texto`;
`aurora/agentes.py`, `_INSTRUCAO_*`)

O texto inteiro do regulamento não entra em instrução de agente nenhum —
incluindo o `atendente` — nem acompanha o histórico. Quando o morador pergunta
algo, `agente_regulamento` chama a tool `consultar_regulamento(consulta)`,
que pontua os artigos pela interseção de termos com a dúvida e devolve só os
artigos relevantes (com capítulo e artigo citados). Como só os artigos do
assunto perguntado pontuam, capítulos de outros assuntos não chegam aos
eventos da sessão — e o custo por chamada ao modelo fica limitado ao trecho
relevante do turno.

**5. Dois moradores, uma reserva**
(`aurora/repositorio.py`, índice `idx_reservas_area_data_ativa` e método
`criar_reserva`)

A exclusividade de área+data não é uma conferência feita antes de gravar: é
um **índice único parcial** do SQLite
(`CREATE UNIQUE INDEX ... ON reservas (area, data) WHERE status = 'ativa'`)
que o banco impõe **no instante do INSERT**. Duas aprovações simultâneas
chegam ao INSERT, uma vence e a outra recebe `ConflitoDeReserva`, que a tool
converte em uma resposta normal ("a data já está reservada") — sem erro de
servidor. O índice vale também para o caso de a conferência de disponibilidade
ter dito "livre" e outra reserva entrar entre a conferência e a gravação.
Códigos de reserva são gerados pelo sistema com verificação de unicidade
contra todos os códigos já usados, inclusive os de reservas canceladas (que
permanecem na tabela com `status = 'cancelada'`), então nunca repetem.

## Como rodar

Pré-requisitos: [uv](https://docs.astral.sh/uv/) (gerencia o Python 3.12 e as
dependências) e uma chave do Google AI Studio.

1. Copie o `.env.example` para `.env` e preencha:

   ```
   GOOGLE_API_KEY=sua-chave
   # Opcional: modelo dos agentes (padrão: gemini-3.5-flash-lite)
   AURORA_MODEL=
   ```

   Escolha um modelo disponível na sua conta do Google AI Studio; o fluxo
   completo faz algumas dezenas de chamadas ao modelo. Se a conta bater o
   limite por minuto (429), a API espera o tempo indicado pelo próprio Gemini
   e repete a chamada automaticamente (ver `aurora/modelos.py`).

2. Instale as dependências:

   ```
   uv sync
   ```

3. Restaure os dados iniciais do condomínio (com a API parada):

   ```
   uv run aurora-restaurar
   ```

   Volta reservas e visitantes ao estado de `dados/` e apaga as sessões.
   Roda-se uma vez antes de subir a API num clone limpo; depois disso só se
   você quiser zerar tudo de novo.

4. Suba a API:

   ```
   uv run aurora-api
   ```

   A API responde em `http://localhost:8000` (host/porta configuráveis pelas
   variáveis `AURORA_HOST`/`AURORA_PORT`).

### Rotas

| Método e caminho | Descrição |
| --- | --- |
| `POST /sessoes` | Cria a sessão do morador: `{"apartamento": "101"}` → `201 {"session_id": "..."}`. |
| `POST /sessoes/{id}/mensagens` | Envia mensagem: `{"texto": "..."}` → `{"resposta": "...", "confirmacoes_pendentes": [...]}`. |
| `POST /sessoes/{id}/confirmacoes` | Responde confirmação pendente: `{"id": "...", "confirmado": true}` → mesmo formato da rota de mensagens; id não pendente nesta sessão → `409`. |
| `GET /sessoes/{id}/eventos` | Todos os eventos da sessão, em ordem, com conteúdo completo. |
| `GET /apartamentos/{ap}/reservas` | Reservas ativas do apartamento (leitura direta, sem modelo). |
| `GET /apartamentos/{ap}/visitantes` | Visitantes autorizados (leitura direta, sem modelo). |

Exemplo de conversa com confirmação:

```
curl -s -X POST localhost:8000/sessoes -H "Content-Type: application/json" -d '{"apartamento": "101"}'
# {"session_id": "..."}

curl -s -X POST localhost:8000/sessoes/$ID/mensagens -H "Content-Type: application/json" \
  -d '{"texto": "Reserve o salão de festas para 2030-04-20"}'
# {"resposta": "A ação precisa da sua confirmação: ...", "confirmacoes_pendentes": [{"id": "...", "acao": "reservar_area", "detalhes": {"area": "salao-de-festas", "data": "2030-04-20"}}]}

curl -s -X POST localhost:8000/sessoes/$ID/confirmacoes -H "Content-Type: application/json" \
  -d '{"id": "$ID_CONFIRMACAO", "confirmado": true}'
# {"resposta": "...", "confirmacoes_pendentes": []}
```

### Estado e dados

- `dados/` — dados oficiais do condomínio, somente leitura, idênticos ao
  repositório base.
- `estado/` — criado em execução (não versionado): `condominio.db` (reservas
  e visitantes) e `sessoes.db` (sessões e eventos do ADK). Apague a pasta ou
  rode `uv run aurora-restaurar` para voltar ao estado inicial.

### Desenvolvimento

- `scripts/simular.py` percorre todo o fluxo do avaliador com um modelo fako
  (sem chave de API): `.venv/Scripts/python.exe scripts/simular.py`.
- `scripts/fluxo_real.py` percorre o mesmo fluxo contra a API de verdade
  (suba a API, restaurando antes, e use `--fase a`, reinicie a API e rode
  `--fase b` para o passo de reinício).
- `adk web` também funciona para inspecionar transferências, tools e
  confirmações em modo interativo: `uv run adk web` e escolha o agente
  `aurora` (usa o `.env` do repositório).
