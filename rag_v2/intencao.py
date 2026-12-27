"""Intenção e pedido em partes, por padrões de palavra (sem LLM).

A LLM de síntese recebe o texto cru e, com modelos gratuitos, responde "a base não cobre"
mesmo com o chunk certo na frente. Dizer o tipo de resposta e as partes do pedido evita isso.
"""

import re

from .dicionario import chave_texto

# (padrão sobre a frase normalizada, instrução). Todas que casarem valem: pedido misto.
_INTENCOES = [
    (re.compile(r"\b(liste|lista|listar|quais|todos|todas)\b"),
     "O jogador quer uma LISTA: liste cada item com o efeito pedido e a citação."),
    (re.compile(r"\b(preco|precos|custo|custos|quanto custa|valor|valores)\b"),
     "O jogador quer VALORES (preço ou custo): cite o número do contexto."),
    (re.compile(r"\b(regra|regras|como funciona|limite|limites)\b"),
     "O jogador quer a REGRA e os seus limites."),
]

_RE_SEPARADOR = re.compile(r"\?|,| e (?=\w)")


def intencao(texto: str) -> str:
    norma = chave_texto(texto)
    return " ".join(instrucao for padrao, instrucao in _INTENCOES if padrao.search(norma))


def partes(texto: str) -> list[str]:
    pedacos = [p.strip() for p in _RE_SEPARADOR.split(texto) if p.strip()]
    return pedacos if len(pedacos) >= 2 else []


def bloco_intencao(texto: str) -> str:
    instrucao = intencao(texto)
    pedidos = partes(texto)
    if not instrucao and not pedidos:
        return ""
    linhas = ["\n\n[PEDIDO DO JOGADOR — gerado pelo sistema]"]
    if instrucao:
        linhas.append(instrucao)
    if pedidos:
        linhas.append("Responda cada item:")
        linhas += [f"{i}) {p}" for i, p in enumerate(pedidos, 1)]
    linhas.append("Diga 'não encontrado no contexto' só para o item que realmente faltar.]")
    return "\n".join(linhas)
