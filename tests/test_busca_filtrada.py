"""Escolha de tabela: a busca por vetor já sai restrita à tabela (não filtra depois)."""

from langchain_core.documents import Document

from rag_core import _busca_filtrada


def _doc(tabela, nome):
    return Document(page_content=f"[{tabela}]\n# {nome}", metadata={"Tabela": tabela, "Nome": nome})


class _Vetorial:
    search_kwargs = {"k": 50}

    def __init__(self, docs):
        self.docs, self.filtro_recebido = docs, None
        self.vectorstore = self

    def similarity_search(self, consulta, k, filter=None):
        self.filtro_recebido = filter
        return [d for d in self.docs if filter is None or d.metadata["Tabela"] == "Alquímicos"][:k]


class _Lexical:
    def __init__(self, docs):
        self.docs = docs

    def invoke(self, consulta):
        return self.docs


class _Retriever:
    def __init__(self, vetorial, lexical):
        self.base_retriever = type("E", (), {"retrievers": [vetorial, lexical]})()


def test_busca_vetorial_recebe_o_filtro_da_tabela_e_devolve_so_ela():
    alq = _doc("Alquímicos", "Pó Azul")
    vetorial = _Vetorial([_doc("Magias", "Teia"), alq, _doc("Alquímicos", "Essência de Mana")])
    docs = _busca_filtrada(_Retriever(vetorial, _Lexical([_doc("Magias", "Bola")])),
                           "itens que recuperam PM", {"Tabela": "Alquímicos"})
    assert vetorial.filtro_recebido.must[0].key == "metadata.Tabela"
    assert vetorial.filtro_recebido.must[0].match.value == "Alquímicos"
    assert [d.metadata["Nome"] for d in docs] == ["Pó Azul", "Essência de Mana"]   # BM25 fora da tabela cai


def test_sem_filtro_nao_mexe_na_busca():
    vetorial = _Vetorial([_doc("Magias", "Teia")])
    _busca_filtrada(_Retriever(vetorial, _Lexical([])), "q", {})
    assert vetorial.filtro_recebido is None
