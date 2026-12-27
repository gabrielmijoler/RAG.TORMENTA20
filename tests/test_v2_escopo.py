"""Pergunta sem escopo: opções de tabela tiradas dos candidatos da busca (sem LLM)."""

from langchain_core.documents import Document

from rag_v2.escopo import escolher, opcoes


def _doc(tabela):
    return Document(page_content="x", metadata={"Tabela": tabela, "Nome": "n"})


def test_opcoes_sao_as_tabelas_mais_frequentes_com_contagem():
    docs = [_doc("Alquímicos")] * 3 + [_doc("Poderes Gerais")] * 2 + [_doc("Armas")]
    assert opcoes(docs) == [("Alquímicos", 3), ("Poderes Gerais", 2), ("Armas", 1)]


def test_opcoes_limitam_a_dez_e_ignoram_documento_sem_tabela():
    docs = [_doc(f"T{i}") for i in range(12)] + [Document(page_content="x", metadata={})]
    assert len(opcoes(docs)) == 10


def test_escolha_por_numero_ou_nome_da_tabela_sem_caixa():
    lista = [("Alquímicos", 3), ("Armas", 1)]
    assert escolher("2", lista) == "Armas"
    assert escolher(" alquímicos ", lista) == "Alquímicos"


def test_enter_ou_escolha_invalida_nao_aplica_escopo():
    lista = [("Alquímicos", 3)]
    assert escolher("", lista) is None
    assert escolher("9", lista) is None
    assert escolher("Magias", lista) is None


def test_nome_da_tabela_vale_sem_acento_e_sem_caixa():
    lista = [("Alquímicos", 3), ("Poderes (Arcanista)", 2)]
    assert escolher("alquimicos", lista) == "Alquímicos"
    assert escolher("PODERES (ARCANISTA)", lista) == "Poderes (Arcanista)"
