"""Passo a passo do personagem para um objetivo, escrito pelo código (o LLM só explica).

O corpus não tem um capítulo de criação de personagem: a ORDEM dos passos é daqui.
O conteúdo de cada passo vem do que o código calcula (`ranqueio`) ou do registro do livro
(citado), e o passo diz quando o sistema não calcula e a escolha é do contexto.
"""

from .ranqueio import Escolha

REGRA_ATRIBUTOS = ("Regras", "Atributos Básicos")


def _linha(e: Escolha) -> str:
    return f"{e.nome} [{e.tabela} > {e.fonte}] ({e.detalhe})"


def _escolha(escolhas: tuple[Escolha, ...], tabela: str) -> str:
    itens = [e for e in escolhas if e.tabela == tabela]
    if not itens:
        return "o sistema não calculou; escolha entre os registros do contexto."
    resto = f" Alternativas: {'; '.join(_linha(e) for e in itens[1:])}." if itens[1:] else ""
    return f"escolha {_linha(itens[0])}.{resto}"


def passo_a_passo_fisico(escolhas: tuple[Escolha, ...]) -> str:
    passos = [
        f"Raça: {_escolha(escolhas, 'Raças')}",
        "Classe: o sistema não ranqueia classes (não há campo de combate comparável); escolha "
        "uma entre as classes do contexto cujos poderes e habilidades aumentam ataque ou dano.",
        "Atributos: ponha o maior valor em Força, que se aplica a Luta e ao dano corpo a corpo "
        "[Regras > Compendio T20]. Defina por pontos ou por rolagens, como a regra permite.",
        "Poderes: pegue os poderes da classe e os Poderes Gerais do contexto que somam ataque "
        "ou dano corpo a corpo.",
        f"Arma: {_escolha(escolhas, 'Armas')}",
        "Melhorias e encantos: use os do contexto que somem ataque ou dano na arma escolhida.",
        "Magias: só se houver no contexto uma que aumente ataque ou dano; senão diga que a base não cobre.",
    ]
    return ("PASSO A PASSO PARA O MÁXIMO DE ATAQUE FÍSICO (ordem e números calculados pelo sistema, "
            "a partir dos campos do livro):\n" + "\n".join(f"{i}) {p}" for i, p in enumerate(passos, 1)))


CRITERIO_FISICO = "bônus de ataque ou de dano (cite o número que está no texto)"
# camada do resumo -> passo da ficha (o código decide onde cada linha entra)
_CAMADAS_DO_PASSO = {
    "Classe": ("Classes",),
    "Poderes": ("Poderes Gerais", "Poderes de Raça"),
    "Melhorias e encantos": ("Melhorias de Item", "Encantamentos de Itens Mágicos"),
    "Magias": ("Magias",),
}


def _do_contexto(resumos: dict[str, list[str]], tabelas: tuple[str, ...]) -> str:
    linhas = [linha for t in tabelas for linha in resumos.get(t, [])]
    return "\n   ".join(linhas) if linhas else "a base consultada não cobre este ponto."


def montar_ficha(escolhas: tuple[Escolha, ...], resumos: dict[str, list[str]]) -> str:
    """Ficha final escrita pelo código: raça, atributo e arma saem do cálculo, o resto dos resumos."""
    def primeira(tabela: str) -> str:
        itens = [e for e in escolhas if e.tabela == tabela]
        return _linha(itens[0]) if itens else "o sistema não calculou."

    itens = [
        ("Raça", primeira("Raças")),
        ("Classe", _do_contexto(resumos, _CAMADAS_DO_PASSO["Classe"])
         + "\n   (o sistema não ranqueia classes: escolha uma destas.)"),
        ("Atributos", "maior valor em Força, que se aplica a Luta e ao dano corpo a corpo "
                      "[Regras > Compendio T20]; defina por pontos ou rolagens."),
        ("Poderes", _do_contexto(resumos, _CAMADAS_DO_PASSO["Poderes"])),
        ("Arma", primeira("Armas")),
        ("Melhorias e encantos", _do_contexto(resumos, _CAMADAS_DO_PASSO["Melhorias e encantos"])),
        ("Magias", _do_contexto(resumos, _CAMADAS_DO_PASSO["Magias"])),
    ]
    return "FICHA — MÁXIMO DE ATAQUE FÍSICO\n" + "\n".join(
        f"{i}) {nome}: {texto}" for i, (nome, texto) in enumerate(itens, 1))
