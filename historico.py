"""Histórico do chat que vai ao LLM: a conversa inteira, como nos chats comerciais.

Só o teto de tamanho tira mensagens, das mais antigas; quem as resume é o index.py.
"""

from langchain_core.messages import AIMessage


def dividir_historico(mensagens: list, max_chars: int) -> tuple[list, list]:
    """(antigas, mantidas): as antigas passaram do teto e viram resumo."""
    usado, mantidas = 0, []
    for m in reversed(mensagens):
        usado += len(m.content)
        if usado > max_chars:
            break
        mantidas.append(m)
    mantidas.reverse()
    # não começa por uma resposta solta: o par pergunta/resposta fica inteiro
    while mantidas and isinstance(mantidas[0], AIMessage):
        mantidas.pop(0)
    return mensagens[:len(mensagens) - len(mantidas)], mantidas


def limitar_historico(mensagens: list, max_chars: int) -> list:
    return dividir_historico(mensagens, max_chars)[1]
