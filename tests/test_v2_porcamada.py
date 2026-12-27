from langchain_core.documents import Document

from rag_v2.passos import montar_ficha
from rag_v2.porcamada import SEM_RESPOSTA, resumos_por_camada
from rag_v2.ranqueio import Escolha


def _doc(tabela, nome, fonte="T20"):
    return Document(page_content=f"# {nome}", metadata={"Tabela": tabela, "Nome": nome, "Fonte": fonte})


def test_uma_chamada_por_camada_e_camada_sem_resposta_some():
    chamadas = []

    def resumir(pedido, lote):
        chamadas.append(len(lote))
        return SEM_RESPOSTA if lote[0].metadata["Tabela"] == "Magias" else "- Ataque: +2 [Armas > T20]"

    docs = [_doc("Armas", "A"), _doc("Armas", "B"), _doc("Magias", "C")]
    assert resumos_por_camada(docs, "p", resumir) == {"Armas": ["Ataque: +2 [Armas > T20]"]}
    assert sorted(chamadas) == [1, 2]


def test_citacao_de_outra_tabela_ou_sem_citacao_e_descartada():
    texto = "bom [Armas > T20]\nerrado [Magias > T20]\nsem citação nenhuma"
    assert resumos_por_camada([_doc("Armas", "A")], "p", lambda *_: texto) == {"Armas": ["bom [Armas > T20]"]}


def test_falha_do_llm_nao_derruba():
    assert resumos_por_camada([_doc("Armas", "A")], "p", lambda *_: None) == {}


def test_ficha_usa_o_calculo_e_admite_o_que_a_base_nao_cobre():
    escolhas = (Escolha("Raças", "Ogro", "T20", 3, "+3 em Força"),
                Escolha("Armas", "Marrão", "T20", 10.5, "dano 4d4"))
    ficha = montar_ficha(escolhas, {"Classes": ["Guerreiro: +1 dano [Classes > T20]"]})
    assert "1) Raça: Ogro" in ficha and "5) Arma: Marrão" in ficha
    assert "Guerreiro: +1 dano" in ficha
    assert "7) Magias: a base consultada não cobre" in ficha
