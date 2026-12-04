"""Assistente virtual do Residencial Aurora.

O pacote expõe ``root_agent`` para ferramentas como o ``adk web`` e concentra
a API em :mod:`aurora.api`.
"""

from aurora.agentes import root_agent

__all__ = ["root_agent"]
