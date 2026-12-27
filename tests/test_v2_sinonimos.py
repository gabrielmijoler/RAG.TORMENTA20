"""Palavras do jogador que o livro não define: mapa curto para tabelas e sinônimos."""

from rag_v2.escopo import priorizar
from rag_v2.sinonimos import dicas_de_tabela


def test_espada_aponta_para_as_tabelas_de_armas():
    assert "Armas" in dicas_de_tabela("quais espadas aumentam o dano?")


def test_pocao_e_preparado_apontam_para_alquimicos():
    assert "Alquímicos" in dicas_de_tabela("liste as poções que curam")
    assert "Alquímicos" in dicas_de_tabela("quais preparados recuperam mana")


def test_item_generico_aponta_para_varias_tabelas_de_objetos():
    dicas = dicas_de_tabela("quais itens recuperam mana?")
    assert {"Alquímicos", "Acessórios", "Equipamentos"} <= set(dicas)


def test_pergunta_sem_palavra_do_mapa_nao_tem_dica():
    assert dicas_de_tabela("qual a regra de iniciativa") == []


def test_menu_poe_primeiro_as_tabelas_que_a_pergunta_aponta_inclusive_por_prefixo():
    opcoes = [("Aventuras", 34), ("Armas Mágicas", 2), ("Alquímicos", 3)]
    assert [t for t, _ in priorizar(opcoes, ["Armas", "Alquímicos"])] == [
        "Armas Mágicas", "Alquímicos", "Aventuras"]


def test_sem_dica_o_menu_fica_como_veio():
    opcoes = [("Aventuras", 34), ("Alquímicos", 3)]
    assert priorizar(opcoes, []) == opcoes

