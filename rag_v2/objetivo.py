"""Pedido de otimização sem nome do jogo ("personagem com o máximo de ataque físico").

Sem classe ou raça citada a pergunta cairia na busca única da v1, que traz lixo.
O código cobre cada camada do build com uma necessidade, no vocabulário do livro;
raça e arma vêm direto dos campos do registro (`ranqueio`).
shortcut: só objetivos cadastrados em OBJETIVOS, cadastre outro quando faltar.
"""

from .dicionario import Dicionario, chave_texto
from .passos import REGRA_ATRIBUTOS, passo_a_passo_fisico
from .tipo import PALAVRAS_DE_BUILD
from .tipos import Necessidade

_GATILHOS = PALAVRAS_DE_BUILD | {"crie", "criar", "monte", "maximo", "maxima"}

# palavras do objetivo (basta casar 2) -> (tabela, sub-consulta no vocabulário do livro)
OBJETIVOS = {
    frozenset({"ataque", "dano", "fisico", "corpo"}): (
        ("Classes", "classe com bônus de ataque e dano corpo a corpo"),
        ("Raças", "raça com bônus de Força"),
        ("Poderes Gerais", "poder de combate que aumenta ataque ou dano"),
        ("Poderes de Raça", "poder que aumenta dano corpo a corpo"),
        ("Armas", "arma corpo a corpo de maior dano e crítico"),
        ("Melhorias de Item", "melhoria de arma que aumenta dano"),
        ("Encantamentos de Itens Mágicos", "encanto de arma que soma dano"),
        ("Magias", "magia que aumenta ataque ou dano"),
    ),
}
# camadas que o código resolve pelo campo do registro (quando o dicionário trouxe a escolha)
_CALCULADAS = frozenset({"Raças", "Armas"})


def objetivo(texto: str, dicionario: Dicionario) -> tuple[tuple[Necessidade, ...], str]:
    """(necessidades, recomendação escrita pelo código); ((), "") se não for um objetivo."""
    palavras = set(chave_texto(texto).split())
    if not palavras & _GATILHOS:
        return (), ""
    for chaves, camadas in OBJETIVOS.items():
        if len(chaves & palavras) < 2:
            continue
        escolhas = dicionario.fisico
        calculadas = {e.tabela for e in escolhas}
        saida = []
        for tabela, sub in camadas:
            if tabela not in dicionario.tabelas:
                continue
            if tabela in _CALCULADAS and tabela in calculadas:
                saida += [Necessidade(f"{sub}: {e.nome} ({e.detalhe})", tabela, e.nome, registro=e.nome)
                          for e in escolhas if e.tabela == tabela]
            else:
                saida.append(Necessidade(sub, tabela, tabela))
        tabela, nome = REGRA_ATRIBUTOS   # a regra que prova "Força vale para Luta e dano"
        if tabela in dicionario.tabelas:
            saida.append(Necessidade("regra dos atributos (Força em Luta e dano)", tabela, nome, registro=nome))
        return tuple(saida), passo_a_passo_fisico(escolhas)
    return (), ""
