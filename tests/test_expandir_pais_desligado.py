"""EXPANDIR_PAIS=0 entrega o chunk achado (<=1.100 caracteres), não o registro pai inteiro."""

import pytest
from langchain_core.documents import Document

import rag_core as rc

META = {"Tabela": "Magias", "Fonte": "Tormenta20 - Jogo do Ano", "Tipo": "magia",
        "Nome": "Bola de Fogo", "id": "bola-de-fogo", "arquivo": "magics.ts", "export": "spells"}


@pytest.fixture
def pai(monkeypatch):
    corpo = "# Bola de Fogo\n…parte 1…\nDescrição: esfera de fogo.\nEfeito: d8 de dano."
    monkeypatch.setitem(rc._REGISTRO_PAI, rc._chave_pai(META), corpo)
    return [Document(page_content="[Magias > Tormenta20 - Jogo do Ano]\n# Bola de Fogo\n…parte 1…",
                     metadata=dict(META))]


def test_por_padrao_o_filho_vira_o_pai_inteiro(pai):
    assert "Efeito: d8 de dano." in rc._expandir_pais(pai)[0].page_content


def test_com_expandir_pais_zero_o_chunk_passa_intacto(pai, monkeypatch):
    monkeypatch.setenv("EXPANDIR_PAIS", "0")
    assert rc._expandir_pais(pai) == pai
