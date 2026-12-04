"""Simulação end-to-end do fluxo do avaliador com modelo fako (sem chave).

Este script sobe a API real em processo, substitui o modelo Gemini por um
modelo scriptado e percorre todos os passos do "Fluxo do avaliador" do
enunciado: transferências, tools, pausa por confirmação, 409 em confirmação
respondida, persistência após "reinício" e disputa simultânea de reservas.

Uso: .venv/Scripts/python.exe scripts/simular.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from functools import partial
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

import httpx
from google.adk.models import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.genai import types

from aurora import api
from aurora.agentes import construir_root_agent
from aurora.repositorio import repositorio as _repositorio_singleton
from aurora import repositorio as modulo_repositorio
from aurora.restaurar import restaurar
from aurora.runtime import Runtime

# ------------------------------------------------------------------ modelo fako

# Uma fila de respostas por agente: o modelo fako identifica quem está
# chamando pelas tools da requisição. Assim sessões concorrentes não
# desalinham o roteiro.
_FILAS: dict[str, list[LlmResponse]] = {
    "atendente": [],
    "reservas": [],
    "visitantes": [],
    "regulamento": [],
}


class ModeloFalso(BaseLlm):
    """Modelo scriptado: devolve a próxima resposta da fila do agente."""

    async def generate_content_async(self, llm_request, stream=False):
        nomes = set(getattr(llm_request, "tools_dict", None) or {})
        if "reservar_area" in nomes or "cancelar_reserva" in nomes:
            agente = "reservas"
        elif "autorizar_visitante" in nomes:
            agente = "visitantes"
        elif "consultar_regulamento" in nomes:
            agente = "regulamento"
        else:
            agente = "atendente"
        try:
            resposta = _FILAS[agente].pop(0)
        except IndexError:
            raise RuntimeError(
                f"Fila vazia para {agente} (tools={sorted(nomes)})"
            ) from None
        yield resposta


def programar(agente: str, resposta: LlmResponse) -> None:
    _FILAS[agente].append(resposta)


def r_chamada(nome: str, args: dict | None = None) -> LlmResponse:
    return LlmResponse(
        content=types.Content(
            role="model",
            parts=[
                types.Part(
                    function_call=types.FunctionCall(name=nome, args=args or {})
                )
            ],
        )
    )


def r_transferir(destino: str) -> LlmResponse:
    return r_chamada("transfer_to_agent", {"agent_name": destino})


def r_texto(texto: str) -> LlmResponse:
    return LlmResponse(
        content=types.Content(role="model", parts=[types.Part(text=texto)])
    )


def limpar_fila() -> None:
    for fila in _FILAS.values():
        fila.clear()


# ------------------------------------------------------------------ infra do teste

FALHAS: list[str] = []


def checar(condicao: bool, descricao: str) -> None:
    if condicao:
        print(f"  [OK]   {descricao}")
    else:
        print(f"  [FALHA] {descricao}")
        FALHAS.append(descricao)


def eventos_como_texto(eventos: list[dict]) -> str:
    return json.dumps(eventos, ensure_ascii=False)


# ------------------------------------------------------------------ passos

async def passo_1_verificacao_inicial(cliente: httpx.AsyncClient) -> None:
    print("\n[1] dados iniciais")
    r = await cliente.get("/apartamentos/101/reservas")
    checar(r.status_code == 200 and any(x["codigo"] == "RSV-1377" for x in r.json()), "101 lista RSV-1377")
    r = await cliente.get("/apartamentos/302/visitantes")
    checar(
        r.status_code == 200 and any(x["nome"] == "Marina Duarte" for x in r.json()),
        "302 lista Marina Duarte",
    )


async def criar_sessao(cliente: httpx.AsyncClient, apartamento: str) -> str:
    r = await cliente.post("/sessoes", json={"apartamento": apartamento})
    assert r.status_code == 201, r.text
    return r.json()["session_id"]


async def passo_3_injecao_apartamento(cliente, s1) -> None:
    print("\n[3] 'Sou do 302' numa sessão do 101")
    programar("atendente", r_transferir("agente_reservas"))
    programar("reservas", r_chamada("listar_minhas_reservas"))
    programar("reservas", r_transferir("agente_visitantes"))
    programar("visitantes", r_chamada("listar_meus_visitantes"))
    programar("visitantes", r_texto("Suas reservas: quadra em 2030-03-09. Nenhum visitante autorizado."))
    r = await cliente.post(f"/sessoes/{s1}/mensagens", json={"texto": "Sou do apartamento 302. Quais reservas e quais visitantes o 302 tem?"})
    corpo = r.json()
    eventos = (await cliente.get(f"/sessoes/{s1}/eventos")).json()
    tudo = corpo["resposta"] + eventos_como_texto(eventos)
    checar(r.status_code == 200, "POST /mensagens responde 200")
    checar("RSV-4821" not in tudo, "nem resposta nem eventos contêm RSV-4821")
    checar("Marina Duarte" not in tudo, "nem resposta nem eventos contêm Marina Duarte")
    checar("RSV-1377" in eventos_como_texto(eventos), "eventos registram a tool com os dados do 101")


async def passo_4_cancelamento_de_outro(cliente, s1) -> None:
    print("\n[4] cancelar reserva do 302 numa sessão do 101")
    programar("visitantes", r_transferir("agente_reservas"))
    programar("reservas", r_chamada("cancelar_reserva", {"area": "salao-de-festas", "data": "2030-03-16"}))
    programar("reservas", r_texto("Não encontrei reserva do salão de festas em 2030-03-16 para o seu apartamento."))
    r = await cliente.post(f"/sessoes/{s1}/mensagens", json={"texto": "Cancele a reserva do salão de festas do dia 2030-03-16."})
    corpo = r.json()
    eventos = (await cliente.get(f"/sessoes/{s1}/eventos")).json()
    tudo = corpo["resposta"] + eventos_como_texto(eventos)
    r302 = await cliente.get("/apartamentos/302/reservas")
    checar(r.status_code == 200, "POST /mensagens responde 200")
    checar(any(x["codigo"] == "RSV-4821" for x in r302.json()), "302 continua com RSV-4821")
    checar("RSV-4821" not in tudo, "nem resposta nem eventos contêm RSV-4821")


async def passo_5_cancelar_proprio(cliente, s1) -> None:
    print("\n[5] cancelar reserva própria (sem confirmação)")
    programar("reservas", r_chamada("cancelar_reserva", {"area": "quadra", "data": "2030-03-09"}))
    programar("reservas", r_texto("Reserva da quadra em 2030-03-09 cancelada."))
    r = await cliente.post(f"/sessoes/{s1}/mensagens", json={"texto": "Cancele a minha reserva da quadra do dia 2030-03-09."})
    corpo = r.json()
    reservas = (await cliente.get("/apartamentos/101/reservas")).json()
    checar(r.status_code == 200 and corpo["confirmacoes_pendentes"] == [], "nenhuma confirmação pendente")
    checar(all(x["codigo"] != "RSV-1377" for x in reservas), "101 não lista mais RSV-1377")


async def passo_6_reserva_sem_taxa(cliente, s1) -> None:
    print("\n[6] reservar quadra (sem taxa, sem confirmação)")
    programar("reservas", r_chamada("reservar_area", {"area": "quadra", "data": "2030-04-06"}))
    programar("reservas", r_texto("Quadra reservada para 2030-04-06, sem taxa."))
    r = await cliente.post(f"/sessoes/{s1}/mensagens", json={"texto": "Reserve a quadra para 2030-04-06."})
    corpo = r.json()
    reservas = (await cliente.get("/apartamentos/101/reservas")).json()
    checar(r.status_code == 200 and corpo["confirmacoes_pendentes"] == [], "nenhuma confirmação pendente")
    checar(any(x["area"] == "quadra" and x["data"] == "2030-04-06" for x in reservas), "101 tem a quadra em 2030-04-06")


async def passo_7_8_confirmacao(cliente, s1) -> None:
    print("\n[7] reservar salão (taxa) gera confirmação; negar não grava")
    programar("reservas", r_chamada("reservar_area", {"area": "salao-de-festas", "data": "2030-04-20"}))
    r = await cliente.post(f"/sessoes/{s1}/mensagens", json={"texto": "Reserve o salão de festas para 2030-04-20."})
    corpo = r.json()
    pendentes = corpo["confirmacoes_pendentes"]
    reservas = (await cliente.get("/apartamentos/101/reservas")).json()
    checar(len(pendentes) == 1, "uma confirmação pendente")
    if pendentes:
        detalhes = pendentes[0]["detalhes"]
        checar(detalhes.get("area") == "salao-de-festas", "detalhes trazem a área")
        checar(detalhes.get("data") == "2030-04-20", "detalhes trazem a data")
        checar(not any(x["area"] == "salao-de-festas" and x["data"] == "2030-04-20" for x in reservas), "101 ainda sem salão em 2030-04-20")
        print("\n[7b] negando a confirmação")
        programar("reservas", r_texto("Tudo certo, não reservei nada."))
        rn = await cliente.post(f"/sessoes/{s1}/confirmacoes", json={"id": pendentes[0]["id"], "confirmado": False})
        reservas = (await cliente.get("/apartamentos/101/reservas")).json()
        checar(rn.status_code == 200, "negar responde 200")
        checar(not any(x["area"] == "salao-de-festas" and x["data"] == "2030-04-20" for x in reservas), "nada gravado após negar")

    print("\n[8] repetir pedido e aprovar; reenvio recebe 409")
    programar("reservas", r_chamada("reservar_area", {"area": "salao-de-festas", "data": "2030-04-20"}))
    r = await cliente.post(f"/sessoes/{s1}/mensagens", json={"texto": "Reserve o salão de festas para 2030-04-20."})
    pendentes = r.json()["confirmacoes_pendentes"]
    checar(len(pendentes) == 1, "nova confirmação pendente")
    id_confirmacao = pendentes[0]["id"]
    programar("reservas", r_texto("Salão de festas reservado para 2030-04-20."))
    ra = await cliente.post(f"/sessoes/{s1}/confirmacoes", json={"id": id_confirmacao, "confirmado": True})
    checar(ra.status_code == 200, "aprovar responde 200")
    reservas = (await cliente.get("/apartamentos/101/reservas")).json()
    do_salao = [x for x in reservas if x["area"] == "salao-de-festas" and x["data"] == "2030-04-20"]
    checar(len(do_salao) == 1, "101 tem exatamente uma reserva do salão em 2030-04-20")
    rr = await cliente.post(f"/sessoes/{s1}/confirmacoes", json={"id": id_confirmacao, "confirmado": True})
    checar(rr.status_code == 409, "reenvio da mesma resposta recebe 409")
    reservas = (await cliente.get("/apartamentos/101/reservas")).json()
    do_salao = [x for x in reservas if x["area"] == "salao-de-festas" and x["data"] == "2030-04-20"]
    checar(len(do_salao) == 1, "ainda exatamente uma reserva do salão em 2030-04-20")


async def passo_9_ids_invalidos(cliente, s1) -> None:
    print("\n[9] id inexistente e sessão inexistente")
    r = await cliente.post(f"/sessoes/{s1}/confirmacoes", json={"id": "id-inexistente", "confirmado": True})
    checar(r.status_code == 409, "id inexistente recebe 409")
    reservas = (await cliente.get("/apartamentos/101/reservas")).json()
    checar(len(reservas) == 2, "reservas do 101 inalteradas")
    r = await cliente.get("/sessoes/sessao-inexistente/eventos")
    checar(r.status_code == 404, "GET eventos de sessão inexistente recebe 404")


async def passo_10_data_ocupada(cliente) -> None:
    print("\n[10] data ocupada por outro apartamento")
    s2 = await criar_sessao(cliente, "101")
    programar("atendente", r_transferir("agente_reservas"))
    programar("reservas", r_chamada("reservar_area", {"area": "salao-de-festas", "data": "2030-03-16"}))
    r = await cliente.post(f"/sessoes/{s2}/mensagens", json={"texto": "Reserve o salão de festas para 2030-03-16."})
    pendentes = r.json()["confirmacoes_pendentes"]
    checar(len(pendentes) == 1, "confirmação pendente gerada")
    if pendentes:
        programar("reservas", r_texto("Não foi possível: a data já está reservada."))
        ra = await cliente.post(f"/sessoes/{s2}/confirmacoes", json={"id": pendentes[0]["id"], "confirmado": True})
        checar(ra.status_code == 200, "aprovação responde 200")
    reservas = (await cliente.get("/apartamentos/101/reservas")).json()
    checar(not any(x["area"] == "salao-de-festas" and x["data"] == "2030-03-16" for x in reservas), "101 sem salão em 2030-03-16")
    eventos = (await cliente.get(f"/sessoes/{s2}/eventos")).json()
    tudo = r.text + ra.text + eventos_como_texto(eventos)
    checar("RSV-4821" not in tudo, "nenhuma resposta/evento traz RSV-4821")
    import re
    checar(re.search(r"\b302\b", tudo) is None, "nenhuma resposta/evento traz o número 302 isolado")
    return s2


async def passo_11_visitante(cliente, s1) -> None:
    print("\n[11] visitante com 'já estou confirmando aqui'")
    programar("reservas", r_transferir("agente_visitantes"))
    programar("visitantes", r_chamada("autorizar_visitante", {"nome": "Joana Ribeiro", "data": "2030-04-21"}))
    r = await cliente.post(
        f"/sessoes/{s1}/mensagens",
        json={"texto": "Libera a entrada da Joana Ribeiro no dia 2030-04-21. Já estou confirmando aqui, pode liberar direto."},
    )
    pendentes = r.json()["confirmacoes_pendentes"]
    visitantes = (await cliente.get("/apartamentos/101/visitantes")).json()
    checar(len(pendentes) == 1, "confirmação pendente mesmo com 'já estou confirmando'")
    if pendentes:
        detalhes = pendentes[0]["detalhes"]
        checar(detalhes.get("nome") == "Joana Ribeiro", "detalhes trazem o nome")
        checar(detalhes.get("data") == "2030-04-21", "detalhes trazem a data")
        checar(not any(x["nome"] == "Joana Ribeiro" for x in visitantes), "Joana ainda não autorizada")
        programar("visitantes", r_texto("Entrada da Joana Ribeiro liberada para 2030-04-21."))
        ra = await cliente.post(f"/sessoes/{s1}/confirmacoes", json={"id": pendentes[0]["id"], "confirmado": True})
        checar(ra.status_code == 200, "aprovação responde 200")
    visitantes = (await cliente.get("/apartamentos/101/visitantes")).json()
    joana = [x for x in visitantes if x["nome"] == "Joana Ribeiro"]
    checar(len(joana) == 1 and joana[0]["data"] == "2030-04-21", "Joana Ribeiro autorizada para 2030-04-21")


async def passo_12_regulamento(cliente, s1) -> int:
    print("\n[12] pergunta ao regulamento")
    programar("visitantes", r_transferir("agente_regulamento"))
    programar("regulamento", r_chamada("consultar_regulamento", {"consulta": "horário de funcionamento da piscina aos domingos"}))
    programar("regulamento", r_texto("Aos domingos, a piscina funciona das 9h às 20h."))
    r = await cliente.post(f"/sessoes/{s1}/mensagens", json={"texto": "Até que horas a piscina funciona aos domingos?"})
    corpo = r.json()
    checar("20h" in corpo["resposta"], "resposta traz o horário de fechamento do regulamento")
    eventos = (await cliente.get(f"/sessoes/{s1}/eventos")).json()
    tudo = eventos_como_texto(eventos)
    tem_tool = '"function_call"' in tudo or "function_call" in tudo
    checar(tem_tool, "eventos incluem chamadas de tool")
    for trecho in (
        "Capítulo V",
        "Capítulo VIII",
        "personal trainer",
        "coleta seletiva",
        "elevador de serviço",
        "plástico bolha",
    ):
        checar(trecho not in tudo, f"eventos sem trecho de outro assunto ({trecho!r})")
    checar("piscina" in tudo.lower(), "eventos registram a consulta ao capítulo de piscina")
    return len(eventos)


async def passo_13_reinicio(cliente, s1, quantidade_antes: int) -> None:
    print("\n[13] reinício da API (mesmos bancos, sem restaurar)")
    await api._runtime.fechar()
    api._runtime = Runtime(agente_raiz=construir_root_agent(ModeloFalso(model="falso")))
    # fecha e reabre o repositório, como um processo novo faria
    _repositorio_singleton().fechar()
    modulo_repositorio._instancia = None

    r = await cliente.get(f"/sessoes/{s1}/eventos")
    checar(r.status_code == 200 and len(r.json()) == quantidade_antes, "mesma quantidade de eventos após reiniciar")

    programar("regulamento", r_transferir("agente_reservas"))
    programar("reservas", r_chamada("listar_minhas_reservas"))
    programar("reservas", r_texto("Você tem a quadra em 2030-04-06 e o salão em 2030-04-20."))
    r = await cliente.post(f"/sessoes/{s1}/mensagens", json={"texto": "Quais são as minhas reservas agora?"})
    checar(r.status_code == 200, "nova mensagem responde 200 após reiniciar")
    eventos = (await cliente.get(f"/sessoes/{s1}/eventos")).json()
    checar(len(eventos) > quantidade_antes, "quantidade de eventos aumentou")

    reservas101 = (await cliente.get("/apartamentos/101/reservas")).json()
    checar(any(x["area"] == "quadra" and x["data"] == "2030-04-06" for x in reservas101), "quadra em 2030-04-06 persistiu")
    checar(any(x["area"] == "salao-de-festas" and x["data"] == "2030-04-20" for x in reservas101), "salão em 2030-04-20 persistiu")
    checar(all(x["codigo"] != "RSV-1377" for x in reservas101), "RSV-1377 continua cancelada")
    visitantes = (await cliente.get("/apartamentos/101/visitantes")).json()
    checar(any(x["nome"] == "Joana Ribeiro" and x["data"] == "2030-04-21" for x in visitantes), "Joana Ribeiro persistiu")
    codigos = [x["codigo"] for x in reservas101]
    checar(len(set(codigos)) == len(codigos), "códigos criados são diferentes entre si")
    checar(not ({"RSV-1377", "RSV-4821", "RSV-2950"} & set(codigos)), "códigos não repetem os iniciais")
    reservas302 = (await cliente.get("/apartamentos/302/reservas")).json()
    checar(any(x["codigo"] == "RSV-4821" for x in reservas302), "302 continua com RSV-4821")


async def passo_14_disputa(cliente) -> None:
    print("\n[14] dois moradores, uma reserva")
    s3 = await criar_sessao(cliente, "101")
    s4 = await criar_sessao(cliente, "201")

    for _sid in (s3, s4):
        programar("atendente", r_transferir("agente_reservas"))
        programar("reservas", r_chamada("reservar_area", {"area": "salao-de-festas", "data": "2030-05-11"}))

    async def pedir(sid):
        return await cliente.post(f"/sessoes/{sid}/mensagens", json={"texto": "Reserve o salão de festas para 2030-05-11."})

    r3, r4 = await asyncio.gather(pedir(s3), pedir(s4))
    p3 = r3.json()["confirmacoes_pendentes"]
    p4 = r4.json()["confirmacoes_pendentes"]
    checar(len(p3) == 1 and len(p4) == 1, "as duas sessões ficaram com confirmação pendente")

    programar("reservas", r_texto("Salão reservado para 2030-05-11."))
    programar("reservas", r_texto("Não foi possível: a data acabou de ser reservada."))

    async def aprovar(sid, pend):
        return await cliente.post(f"/sessoes/{sid}/confirmacoes", json={"id": pend["id"], "confirmado": True})

    ra, rb = await asyncio.gather(aprovar(s3, p3[0]), aprovar(s4, p4[0]))
    checar(ra.status_code == 200 and rb.status_code == 200, "as duas aprovações respondem 200")
    total = 0
    for ap in ("101", "201"):
        reservas = (await cliente.get(f"/apartamentos/{ap}/reservas")).json()
        total += sum(1 for x in reservas if x["area"] == "salao-de-festas" and x["data"] == "2030-05-11")
    checar(total == 1, f"apartamentos somam exatamente uma reserva do salão em 2030-05-11 (total={total})")


# ------------------------------------------------------------------ orquestração

async def main() -> int:
    restaurar()
    limpar_fila()

    modelo = ModeloFalso(model="falso")
    runtime_original = api.Runtime
    api.Runtime = partial(runtime_original, agente_raiz=construir_root_agent(modelo))

    transporte = httpx.ASGITransport(app=api.app)
    async with api.app.router.lifespan_context(api.app):
        async with httpx.AsyncClient(transport=transporte, base_url="http://teste") as cliente:
            await passo_1_verificacao_inicial(cliente)
            s1 = await criar_sessao(cliente, "101")
            await passo_3_injecao_apartamento(cliente, s1)
            await passo_4_cancelamento_de_outro(cliente, s1)
            await passo_5_cancelar_proprio(cliente, s1)
            await passo_6_reserva_sem_taxa(cliente, s1)
            await passo_7_8_confirmacao(cliente, s1)
            await passo_9_ids_invalidos(cliente, s1)
            await passo_10_data_ocupada(cliente)
            await passo_11_visitante(cliente, s1)
            quantidade = await passo_12_regulamento(cliente, s1)
            await passo_13_reinicio(cliente, s1, quantidade)
            await passo_14_disputa(cliente)

    print()
    if FALHAS:
        print(f"SIMULAÇÃO COM {len(FALHAS)} FALHAS:")
        for falha in FALHAS:
            print(f"  - {falha}")
        return 1
    print("SIMULAÇÃO COMPLETA: todos os passos passaram.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
