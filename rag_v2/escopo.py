"""Pergunta sem escopo: oferece as tabelas dos candidatos da busca para o jogador escolher.

Sem LLM: as opções são as tabelas mais frequentes entre os candidatos (os rótulos
reais do corpus), e a escolha vira um filtro só para essa pergunta.
"""

import unicodedata
from collections import Counter

MAX_OPCOES = 10


def _sem_acento(texto: str) -> str:
    base = unicodedata.normalize("NFD", texto.lower())
    return "".join(c for c in base if not unicodedata.combining(c))


def opcoes(docs) -> list[tuple[str, int]]:
    contagem = Counter(d.metadata.get("Tabela") for d in docs if d.metadata.get("Tabela"))
    return contagem.most_common(MAX_OPCOES)


def priorizar(lista: list[tuple[str, int]], dicas: list[str]) -> list[tuple[str, int]]:
    """Tabelas que a pergunta aponta (por prefixo) vêm primeiro; o resto mantém a ordem."""
    def aponta(tabela: str) -> bool:
        return any(_sem_acento(tabela).startswith(_sem_acento(d)) for d in dicas)

    return [o for o in lista if aponta(o[0])] + [o for o in lista if not aponta(o[0])]


def escolher(resposta: str, lista: list[tuple[str, int]]) -> str | None:
    """'2' ou o nome da tabela (sem caixa) -> tabela; Enter ou inválido -> None."""
    texto = resposta.strip()
    if texto.isdigit() and 1 <= int(texto) <= len(lista):
        return lista[int(texto) - 1][0]
    for tabela, _ in lista:
        if _sem_acento(texto) == _sem_acento(tabela):
            return tabela
    return None
