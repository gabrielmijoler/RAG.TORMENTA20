"""Modelo descontinuado (HTTP 410 'Gone') tem que pular para o próximo, sem derrubar o chat."""

from rag_core import e_modelo_indisponivel


def test_410_gone_do_provedor_e_modelo_indisponivel():
    erro = Exception("Error code: 410 - {'title': 'Gone', 'status': 410, 'detail': "
                     "\"The model 'meta/llama-3.1-70b-instruct' has reached its end of life\"}")
    assert e_modelo_indisponivel(erro)
