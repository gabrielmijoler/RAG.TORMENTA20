"""Siglas definidas pelo próprio livro ("Pontos de Mana (PM)") viram equivalências na busca."""

from rag_v2.equivalencias import expandir, extrair

TEXTOS = [
    "✦ Pontos de Mana (PM)\nPontos de mana são uma medida de sua energia.",
    "♥ Pontos de Vida (PV)\nPontos de vida são uma medida de seu vigor.",
    "Limite de Pontos de Insanidade (PI) é o máximo.",
    "Redução de Dano (RD) reduz o dano recebido.",
    "Texto sem sigla nenhuma (como esta) não gera grupo.",
]


def _grupos():
    return extrair(TEXTOS)


def test_sigla_e_frase_formam_um_grupo_e_pontos_de_x_inclui_x():
    grupos = {g for g in _grupos()}
    assert frozenset({"pm", "pontos de mana", "mana"}) in grupos
    assert frozenset({"pv", "pontos de vida", "vida"}) in grupos


def test_frase_so_vale_se_as_iniciais_batem_com_a_sigla():
    grupos = _grupos()
    assert frozenset({"pi", "pontos de insanidade", "insanidade"}) in grupos     # "Limite de" ficou de fora
    assert frozenset({"rd", "redução de dano"}) in grupos                      # sem "dano" solto


def test_expandir_acrescenta_os_termos_que_faltam_nos_dois_sentidos():
    grupos = _grupos()
    assert expandir("quais itens recuperam mana?", grupos) == "quais itens recuperam mana? PM pontos de mana"
    assert expandir("item que recupera PM", grupos) == "item que recupera PM mana pontos de mana"
    assert expandir("quanto de vida recupera?", grupos).endswith("PV pontos de vida")


def test_expandir_nao_mexe_quando_nada_casa():
    assert expandir("qual o dano da espada?", _grupos()) == "qual o dano da espada?"


def test_expandir_nao_repete_o_que_a_pergunta_ja_tem():
    texto = "quais itens recuperam mana PM?"
    assert expandir(texto, _grupos()).count("PM") == 1
