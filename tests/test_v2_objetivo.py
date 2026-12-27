from rag_v2.dicionario import Dicionario
from rag_v2.objetivo import OBJETIVOS, objetivo
from rag_v2.ranqueio import Escolha

TABELAS = frozenset(t for camadas in OBJETIVOS.values() for t, _ in camadas)
PERGUNTA = "crie um personagem com o maximo de ataque fisico possivel"


def test_pedido_de_maximo_de_ataque_vira_uma_necessidade_por_camada():
    nec, _ = objetivo(PERGUNTA, Dicionario(tabelas=TABELAS))
    assert {n.tabela_alvo for n in nec} == TABELAS


def test_tabela_ausente_do_corpus_nao_gera_necessidade():
    nec, _ = objetivo(PERGUNTA, Dicionario(tabelas=frozenset({"Armas"})))
    assert [n.tabela_alvo for n in nec] == ["Armas"]


def test_pergunta_comum_nao_dispara():
    d = Dicionario(tabelas=TABELAS)
    assert objetivo("qual o dano da espada longa", d) == ((), "")
    assert objetivo("crie um personagem bardo", d) == ((), "")


def test_raca_e_arma_calculadas_pedem_o_registro_exato_e_viram_recomendacao():
    d = Dicionario(tabelas=TABELAS, fisico=(
        Escolha("Raças", "Ogro", "T20", 3, "+3 em Força"),
        Escolha("Armas", "Marrão", "T20", 10.5, "dano 4d4")))
    nec, texto = objetivo(PERGUNTA, d)
    assert {(n.tabela_alvo, n.registro) for n in nec if n.registro} == {("Raças", "Ogro"), ("Armas", "Marrão")}
    assert "Ogro" in texto and "Marrão" in texto and "1)" in texto


def test_passo_a_passo_e_numerado_e_diz_o_que_nao_calcula():
    _, texto = objetivo(PERGUNTA, Dicionario(tabelas=TABELAS))
    assert texto.count("\n") >= 6 and "1) Raça: o sistema não calculou" in texto
    assert "5) Arma:" in texto


def test_regra_de_atributos_entra_como_registro_exato_quando_existe():
    nec, _ = objetivo(PERGUNTA, Dicionario(tabelas=TABELAS | {"Regras"}))
    assert ("Regras", "Atributos Básicos") in {(n.tabela_alvo, n.registro) for n in nec}
