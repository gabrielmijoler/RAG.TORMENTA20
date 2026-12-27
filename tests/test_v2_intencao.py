"""Intenção e pedido em partes: o que o jogador quer, dito à LLM antes da síntese."""

from rag_v2.intencao import bloco_intencao, intencao, partes


def test_pedido_de_lista_pede_lista():
    assert "LISTA" in intencao("liste todos os itens que recuperam PM")


def test_pergunta_de_preco_pede_valores():
    assert "VALORES" in intencao("itens superiores, preço de melhorias")


def test_pergunta_de_regra_pede_a_regra_e_limites():
    assert "REGRA" in intencao("em melhorias de item, qual a regra e valores, tem limite?")


def test_sem_padrao_nao_inventa_intencao():
    assert intencao("oi tudo bem") == ""


def test_pedido_com_varias_partes_vira_lista_numerada():
    assert partes("qual a regra e valores, tem limite?") == ["qual a regra", "valores", "tem limite"]


def test_bloco_vazio_quando_nao_ha_intencao_nem_partes():
    assert bloco_intencao("oi tudo bem") == ""


def test_bloco_traz_o_pedido_e_as_partes_numeradas():
    bloco = bloco_intencao("qual a regra e valores, tem limite?")
    assert "1) qual a regra" in bloco and "2) valores" in bloco and "3) tem limite" in bloco
    assert "não encontrado no contexto" in bloco
