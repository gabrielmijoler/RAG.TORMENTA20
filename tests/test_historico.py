"""Histórico enviado ao LLM: tudo cabe; passando do teto, sai o mais antigo, em pares."""

from langchain_core.messages import AIMessage, HumanMessage

from historico import limitar_historico


def _conversa():
    return [HumanMessage("p1"), AIMessage("r1"), HumanMessage("p2"), AIMessage("r2")]


def test_conversa_dentro_do_teto_vai_inteira():
    assert limitar_historico(_conversa(), 100) == _conversa()


def test_passando_do_teto_sai_o_mais_antigo_sem_resposta_solta():
    saida = limitar_historico(_conversa(), 6)  # cabem 3 mensagens; a 1ª sobra seria r1
    assert [m.content for m in saida] == ["p2", "r2"]


def test_historico_vazio():
    assert limitar_historico([], 100) == []


def test_dividir_devolve_as_antigas_para_virar_resumo():
    from historico import dividir_historico

    antigas, mantidas = dividir_historico(_conversa(), 6)
    assert [m.content for m in antigas] == ["p1", "r1"]
    assert [m.content for m in mantidas] == ["p2", "r2"]
