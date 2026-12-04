"""Configuração central do assistente: caminhos e variáveis de ambiente."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

#: Raiz do repositório (a pasta que contém ``dados/`` e ``aurora/``).
RAIZ = Path(__file__).resolve().parent.parent

#: Dados oficiais do condomínio, somente leitura, versionados no repositório.
PASTA_DADOS = RAIZ / "dados"

#: Estado mutável criado em execução (não versionado).
PASTA_ESTADO = RAIZ / "estado"

#: Banco SQLite com reservas e visitantes (estado do condomínio).
ARQUIVO_CONDOMINIO = PASTA_ESTADO / "condominio.db"

#: Banco SQLite com as sessões e eventos do ADK.
ARQUIVO_SESSOES = PASTA_ESTADO / "sessoes.db"

# Carrega o .env do repositório sem sobrescrever variáveis já definidas.
load_dotenv(RAIZ / ".env")

#: Modelo Gemini usado por todos os agentes (configurável via AURORA_MODEL).
#: Padrão recomendado pelo AI Studio para contas novas; verifique os modelos e
#: limites ativos do seu projeto em https://aistudio.google.com.
MODELO = (os.getenv("AURORA_MODEL") or "").strip() or "gemini-3.5-flash-lite"

#: Nome da aplicação ADK (identifica as sessões no serviço de sessões).
APP_NAME = "aurora"

#: Usuário ADK fixo: a identidade real do morador é o apartamento da sessão.
USUARIO = "morador"

#: Identificador da tool interna do ADK que pede confirmação de execução.
NOME_PEDIDO_CONFIRMACAO = "adk_request_confirmation"
