"""Linguagem do jogador que o livro não define: mapa curto, escrito à mão.

Siglas e nomes que o livro define saem do corpus (`equivalencias.py`). Aqui ficam só as
palavras genéricas ("item", "espada", "poção") e alguns sinônimos de ação, que o corpus não
liga entre si. Cresce com os sinais `/errado`: cada palavra nova entra em `DICAS`.
"""

from .dicionario import chave_texto, singular

# palavra (singular, sem acento) -> prefixos de tabela do corpus (casam "Armas Mágicas" etc.)
_OBJETOS = ("Equipamentos", "Itens Diversos", "Alquímicos", "Acessórios", "Armas", "Armaduras",
            "Esotéricos", "Ferramentas", "Vestuário", "Aparatos", "Itens Mágicos")
_ARMAS = ("Armas", "Melhorias de Item", "Encantamentos de Itens Mágicos")
_ARMADURAS = ("Armaduras", "Melhorias de Item", "Encantamentos de Itens Mágicos")
_ALQUIMIA = ("Alquímicos",)
_COMIDA = ("Alimentos",)
DICAS: dict[str, tuple[str, ...]] = {
    **dict.fromkeys(["item", "itens", "objeto", "equipamento"], _OBJETOS),
    **dict.fromkeys(["arma", "espada", "machado", "lanca", "arco", "adaga", "besta", "maca",
                     "martelo"], _ARMAS),
    **dict.fromkeys(["armadura", "escudo"], _ARMADURAS),
    **dict.fromkeys(["pocao", "preparado", "veneno", "catalisador", "alquimico"], _ALQUIMIA),
    **dict.fromkeys(["comida", "bebida", "prato", "refeicao", "alimento"], _COMIDA),
    **dict.fromkeys(["melhoria", "aprimoramento"], ("Melhorias de Item",)),
    "encanto": ("Encantamentos",), "encantamento": ("Encantamentos",),
    **dict.fromkeys(["magia", "feitico"], ("Magias",)),
    **dict.fromkeys(["montaria", "cavalo", "grifo"], ("Montarias", "Animais")),
    "pericia": ("Perícias",), "raca": ("Raças",), "classe": ("Classes",),
    "condicao": ("Condições",), **dict.fromkeys(["deus", "divindade"], ("Deuses",)),
}

def dicas_de_tabela(texto: str) -> list[str]:
    """Prefixos de tabela que as palavras da pergunta apontam, sem repetir, na ordem em que surgem."""
    saida: list[str] = []
    for palavra in chave_texto(texto).split():
        for prefixo in DICAS.get(palavra) or DICAS.get(singular(palavra), ()):
            if prefixo not in saida:
                saida.append(prefixo)
    return saida
