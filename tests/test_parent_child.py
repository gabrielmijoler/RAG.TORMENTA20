"""Parent-child: o chunk FILHO recuperado e expandido ao registro PAI completo.

Motivo (mq5): o fatiamento (CHUNK_SIZE=900) corta registros grandes e o
groundedness compara a citação com o FILHO no contexto — a resposta citando
o registro inteiro (correto) "fica de fora" e vira TABELA_FORA. Expandir o
filho ao pai DURANTE a recuperação devolve o texto integral sem reindexar o
Qdrant (o payload já carrega arquivo/export/id).

Decisões do plano:
- teto `EXPANSAO_PAI_MAX = 6_000` chars (95% dos registros medidos cabem);
- `_REGISTRO_PAI` vazio = no-op bit a bit (A/B das 61 clássicas intacto);
- deduplicação: 2 filhos do mesmo pai -> UMA cópia do pai no contexto;
- expansão ANTES de `_diversificar` (herda o relevance_score do rerank);
- pai não cabe -> JANELA de EXPANSAO_PAI_MAX posicionada no filho (o corte
  de cabeça perdia o trecho que o reranker ranqueou no fim do registro);
- sanidade filho⊂pai: a chave (arquivo, export, id|Tabela|Nome) pode colidir
  -> se o trecho do filho não existe no pai, o doc passa INTACTO (nunca o
  pai de outro registro entra no contexto com a nota alta do filho);
- dedup pela CHAVE do pai (não pelo texto): com janelas diferentes, 2 filhos
  gerariam 2 textos parciais distintos — a janela fica centrada no 1º filho
  (maior rank) e filhos seguintes fora da janela perdem a evidência.
"""

import os
import shutil
from types import SimpleNamespace

import pytest
from langchain_core.documents import Document

import rag_core as rc

METADATA_FILHO = {
    "Tabela": "Magias",
    "Fonte": "Tormenta20 - Jogo do Ano",
    "Tipo": "magia",
    "Nome": "Bola de Fogo",
    "id": "bola-de-fogo",
    "arquivo": "magics.ts",
    "export": "spells",
}


def _filho(conteudo: str, **meta) -> Document:
    metadata = dict(METADATA_FILHO)
    metadata.update(meta)
    return Document(page_content=conteudo, metadata=metadata)


@pytest.fixture
def registro_pai():
    """`_REGISTRO_PAI` vazio durante o teste; restaura o estado ao terminar."""
    original = dict(rc._REGISTRO_PAI)
    rc._REGISTRO_PAI.clear()
    yield rc._REGISTRO_PAI
    rc._REGISTRO_PAI.clear()
    rc._REGISTRO_PAI.update(original)


def test_continuacao_com_cabecalho_nome_expande_ao_pai(registro_pai):
    """Chunk 2..N leva `# Nome (continuação)`; a expansão o ignora ao ancorar."""
    pai = "# Bola de Fogo\n\n" + "Linha de regra. " * 200
    registro_pai[rc._chave_pai(METADATA_FILHO)] = pai
    prefixo = "[Magias > Tormenta20 - Jogo do Ano]\n"
    trecho = pai[1000:1500]
    filho = _filho(prefixo + rc._CABECALHO_CONTINUACAO.format(nome="Bola de Fogo") + trecho)
    saida = rc._expandir_pais([filho])
    assert saida[0].page_content == prefixo + pai
    assert rc.ULTIMA_EXPANSAO["chave_divergente"] == 0


# ---------- _chave_pai ----------

def test_chave_pai_monta_chave_com_id():
    assert rc._chave_pai(METADATA_FILHO) == ("magics.ts", "spells",
                                             "bola-de-fogo")


def test_chave_pai_fallback_tabela_nome_sem_id():
    """id vazio cai no par Tabela|Nome (0 colisões medido nos 493 fatiados)."""
    sem_id = dict(METADATA_FILHO, id="")
    assert rc._chave_pai(sem_id) == ("magics.ts", "spells",
                                     "Magias|Bola de Fogo")


def test_chave_pai_metadata_incompleta_retorna_none():
    assert rc._chave_pai({}) is None
    # sem arquivo/export não há como localizar o pai
    assert rc._chave_pai({"Tabela": "Magias", "Nome": "Bola de Fogo"}) is None
    # sem identificador (sem id e sem Tabela/Nome) também é no-op
    assert rc._chave_pai({"arquivo": "magics.ts", "export": "spells"}) is None


# ---------- _expandir_pais ----------

def test_expandir_pais_devolve_pai_completo_com_prefixo(registro_pai):
    # o filho precisa EXISTIR dentro do pai (formato real: o pedaço vem do
    # _fatiar do próprio corpo) — fixture fiel à ingestão, assertions iguais
    corpo = ("# Bola de Fogo\n…parte 1…\nDescrição: esfera de fogo.\n"
             "Efeito: d8 de dano de fogo.")
    registro_pai[rc._chave_pai(METADATA_FILHO)] = corpo
    filho = _filho("[Magias > Tormenta20 - Jogo do Ano]\n"
                   "# Bola de Fogo\n…parte 1…",
                   relevance_score=0.9)

    saida = rc._expandir_pais([filho])

    assert len(saida) == 1
    assert saida[0].page_content == (
        "[Magias > Tormenta20 - Jogo do Ano]\n" + corpo
    )
    # herda o relevance_score do rerank (expansão antes do _diversificar)
    assert saida[0].metadata["relevance_score"] == 0.9
    # o filho original não é mutado
    assert "parte 1" in filho.page_content


def test_expandir_pais_com_registro_vazio_e_noop_bit_a_bit(registro_pai):
    """Registry vazio -> mesmos objetos, mesmo conteúdo (A/B intacta)."""
    docs = [
        _filho("[Magias > Tormenta20 - Jogo do Ano]\nconteúdo filho"),
        _filho("[Magias > Tormenta20 - Jogo do Ano]\noutro filho",
               arquivo="outros.ts", export="regras", id="outro"),
    ]

    saida = rc._expandir_pais(docs)

    assert saida == docs
    assert saida[0] is docs[0]
    assert saida[1] is docs[1]


def test_expandir_pais_trunca_pai_no_teto(registro_pai):
    """Pai gigante (max medido = 59.279 chars) truncado em EXPANSAO_PAI_MAX.

    O trecho fica no MEIO do pai: a janela precisa alcançá-lo (o corte de
    cabeça antigo perdia qualquer coisa além do teto).
    """
    registro_pai[rc._chave_pai(METADATA_FILHO)] = (
        "x" * 40_000 + "parte 1" + "y" * 20_000)

    saida = rc._expandir_pais([
        _filho("[Magias > Tormenta20 - Jogo do Ano]\nparte 1")])

    assert len(saida[0].page_content) <= rc.EXPANSAO_PAI_MAX


def test_expandir_pais_deduplica_dois_filhos_do_mesmo_pai(registro_pai):
    corpo = ("# Bola de Fogo\nparte 1 do registro. "
             + "corpo do registro. " * 45 + "\nparte 2 do registro.")
    registro_pai[rc._chave_pai(METADATA_FILHO)] = corpo
    filho_1 = _filho("[Magias > Tormenta20 - Jogo do Ano]\nparte 1 do registro.")
    filho_2 = _filho("[Magias > Tormenta20 - Jogo do Ano]\nparte 2 do registro.")

    saida = rc._expandir_pais([filho_1, filho_2])

    assert len(saida) == 1
    assert saida[0].page_content == (
        "[Magias > Tormenta20 - Jogo do Ano]\n" + corpo
    )


def test_expandir_pais_metadata_incompleta_noop(registro_pai):
    """Filho sem arquivo/export/id não quebra nem é tocado."""
    registro_pai[rc._chave_pai(METADATA_FILHO)] = "# pai completo"
    orfao = Document(page_content="filho órfão", metadata={})

    saida = rc._expandir_pais([orfao])

    assert saida[0] is orfao


# ---------- registro populado pela ingestão ----------

def test_montar_chunks_popula_registro_pai():
    if shutil.which("node") is None or not os.path.isdir(rc.PASTA_DADOS):
        pytest.skip("Node ou ../aTormenta/data indisponivel")
    rc.montar_chunks(verbose=False)

    chaves = list(rc._REGISTRO_PAI)
    assert len(chaves) > 4_500
    # chave sempre (arquivo, export, identificador) completo
    assert all(k[0] and k[1] and k[2] for k in chaves)
    # o pai é o registro INTEIRO — maiores passam de CHUNK_SIZE (3500)
    assert max(len(v) for v in rc._REGISTRO_PAI.values()) > rc.CHUNK_SIZE


# ---------- wiring: recuperar() expande antes do _diversificar ----------

class _BaseFalsa:
    """Base retriever de teste: devolve os docs fixos, qualquer consulta."""

    def __init__(self, docs):
        self._docs = docs

    def invoke(self, consulta: str):
        return list(self._docs)


class _CompressorFalso:
    """Compressor de teste: candidatos intactos, SEM relevance_score
    (força o limiar a ser ignorado — sem score não há o que cortar)."""

    top_n = 12

    def compress_documents(self, documents, query, callbacks=None):
        return list(documents)


def test_recuperar_expande_pais_antes_do_diversificar(registro_pai):
    """2 filhos do MESMO registro -> UMA cópia do pai no contexto final.

    Sem a expansão+dedup, o _diversificar preencheria as vagas com o 2o
    filho (chunk duplicado do mesmo registro); com ela, só o pai completo.
    """
    corpo = ("# Bola de Fogo\nparte 1\n\n"
             + "corpo do registro completo. " * 50 + "\n\nparte 2 final")
    registro_pai[rc._chave_pai(METADATA_FILHO)] = corpo
    filho_1 = _filho(
        "[Magias > Tormenta20 - Jogo do Ano]\n# Bola de Fogo\nparte 1")
    filho_2 = _filho(
        "[Magias > Tormenta20 - Jogo do Ano]\nparte 2 final")
    retriever = SimpleNamespace(
        base_retriever=_BaseFalsa([filho_1, filho_2]),
        base_compressor=_CompressorFalso(),
    )

    saida = rc.recuperar(retriever, "quantos de dano Bola de Fogo causa?")

    assert len(saida) == 1
    assert saida[0].page_content == (
        "[Magias > Tormenta20 - Jogo do Ano]\n" + corpo
    )


# ---------- janela centrada no filho + sanidade de chave (2026-10-08) ----------

def test_expandir_pais_janela_centralizada_no_filho_final(registro_pai):
    """Pai de 40k com o filho no FINAL: a janela segue o filho, não a cabeça.

    O corte `[:EXPANSAO_PAI_MAX]` mantinha só o começo do pai e descartava
    exatamente o trecho que o reranker ranqueou.
    """
    trecho = "Bola de Fogo causa d10 de dano por rodada."
    registro_pai[rc._chave_pai(METADATA_FILHO)] = "z" * 40_000 + trecho
    filho = _filho("[Magias > Tormenta20 - Jogo do Ano]\n" + trecho)

    saida = rc._expandir_pais([filho])

    assert len(saida) == 1
    assert len(saida[0].page_content) <= rc.EXPANSAO_PAI_MAX
    assert saida[0].page_content.startswith(
        "[Magias > Tormenta20 - Jogo do Ano]\n")
    # o trecho do filho está dentro da janela
    assert trecho in saida[0].page_content


def test_expandir_pais_recusa_pai_de_chave_fallback_divergente(registro_pai):
    """Colisão no fallback Tabela|Nome: o pai de OUTRO registro não é usado.

    O registro guarda o último elemento da chave; o filho do registro
    anterior tem o MESMO Tabela|Nome mas outro corpo -> passa intacto em
    vez de entrar no contexto com a nota alta do rerank do filho.
    """
    chave = rc._chave_pai(dict(METADATA_FILHO, id=""))  # fallback Tabela|Nome
    registro_pai[chave] = "# Guerra: outro registro com o mesmo nome"
    filho = _filho("[Magias > Tormenta20 - Jogo do Ano]\n"
                   "# Bola de Fogo\nesfera de fogo que causa d8",
                   id="")  # mesmo fallback -> mesma chave colidida

    saida = rc._expandir_pais([filho])

    assert saida[0] is filho  # intacto: o trecho do filho não está no pai


def test_expandir_pais_dedup_centraliza_janela_no_primeiro_filho(registro_pai):
    """2 filhos do mesmo pai grande em posições distantes -> UMA cópia.

    A janela ancora no 1º filho (maior rank); o 2º, fora da janela, perde a
    evidência — dedup pela CHAVE do pai, não pelo texto (com janelas
    diferentes, o texto seria distinto e viriam 2 parciais).
    """
    trecho_1 = "trecho do filho ranqueado primeiro"
    trecho_2 = "trecho do filho ranqueado depois"
    corpo = ("a" * 20_000 + trecho_1 + "b" * 12_000
             + trecho_2 + "c" * 12_000)
    registro_pai[rc._chave_pai(METADATA_FILHO)] = corpo
    filho_1 = _filho("[Magias > Tormenta20 - Jogo do Ano]\n" + trecho_1)
    filho_2 = _filho("[Magias > Tormenta20 - Jogo do Ano]\n" + trecho_2)

    saida = rc._expandir_pais([filho_1, filho_2])

    assert len(saida) == 1
    assert len(saida[0].page_content) <= rc.EXPANSAO_PAI_MAX
    assert trecho_1 in saida[0].page_content
    assert trecho_2 not in saida[0].page_content  # fora da janela: perde


def test_montar_chunks_real_expande_pequeno_e_grande(registro_pai):
    """Filhos REAIS da ingestão (registro pequeno + grande) pela expansão.

    Pequeno: o pai inteiro, sem cortar. Grande: janela de no máximo
    EXPANSAO_PAI_MAX que mantém o PRÓPRIO filho — o corte de cabeça perdia
    o último pedaço dos pais maiores que o teto.
    """
    if shutil.which("node") is None or not os.path.isdir(rc.PASTA_DADOS):
        pytest.skip("Node ou ../aTormenta/data indisponivel")
    docs = rc.montar_chunks(verbose=False)

    pequeno = None
    grande = None
    for doc in docs:
        chave = rc._chave_pai(doc.metadata)
        pai = rc._REGISTRO_PAI.get(chave)
        if pai is None:
            continue
        prefixo = (f"[{doc.metadata.get('Tabela', '')} > "
                   f"{doc.metadata.get('Fonte', '')}]\n")
        corpo = doc.page_content.removeprefix(prefixo).removeprefix(
            rc._CABECALHO_CONTINUACAO.format(nome=doc.metadata["Nome"]))
        alvo = corpo.strip()
        if not alvo or pai.find(alvo[:80]) < 0:
            continue  # sanidade: filho precisa existir no próprio pai
        if len(pai) <= rc.CHUNK_SIZE and pequeno is None:
            pequeno = (doc, pai, prefixo)
        # filho ALEM do que o corte de cabeça mantinha: o antigo o perdia
        if (len(pai) > rc.EXPANSAO_PAI_MAX and grande is None
                and pai.find(alvo[:80]) > rc.EXPANSAO_PAI_MAX - len(prefixo)):
            grande = (doc, alvo, prefixo)

    assert pequeno is not None, "nenhum filho de registro pequeno no corpus"
    assert grande is not None, "nenhum filho alem do corte de cabeca"
    doc_peq, pai_peq, prefixo_peq = pequeno
    doc_gr, alvo_gr, prefixo_gr = grande

    saida = rc._expandir_pais([doc_peq, doc_gr])

    # pequeno: pai completo, idêntico ao registro renderizado
    assert saida[0].page_content == prefixo_peq + pai_peq
    # grande: <= teto e com o próprio filho dentro da janela
    assert len(saida[1].page_content) <= rc.EXPANSAO_PAI_MAX
    assert saida[1].page_content.startswith(prefixo_gr)
    assert alvo_gr[:80] in saida[1].page_content


# ---------- ULTIMA_EXPANSAO: telemetria da última expansão ----------

def test_ultima_expansao_conta_chave_divergente(registro_pai):
    """Colisão Tabela|Nome: intacto + `chave_divergente` = 1."""
    chave = rc._chave_pai(dict(METADATA_FILHO, id=""))
    registro_pai[chave] = "# Guerra: outro registro com o mesmo nome"
    filho = _filho("[Magias > Tormenta20 - Jogo do Ano]\n"
                   "# Bola de Fogo\nesfera de fogo que causa d8", id="")

    rc._expandir_pais([filho])

    s = rc.ULTIMA_EXPANSAO
    assert s["entrada"] == 1
    assert s["chave_divergente"] == 1
    assert s["expandidos"] == 0
    assert s["registro"] == 1


def test_ultima_expansao_registro_vazio_marca_zero(registro_pai):
    """Registro vazio: saída idêntica e `registro` == 0 (sem expansão)."""
    docs = [
        _filho("[Magias > Tormenta20 - Jogo do Ano]\nfilho A"),
        _filho("[Magias > Tormenta20 - Jogo do Ano]\nfilho B",
               arquivo="outros.ts", export="regras", id="outro"),
    ]

    saida = rc._expandir_pais(docs)

    assert saida == docs
    s = rc.ULTIMA_EXPANSAO
    assert s["registro"] == 0
    assert s["entrada"] == 2
    assert s["sem_pai"] == 2
    assert s["expandidos"] == 0


def test_ultima_expansao_sem_chave_valida_conta_sem_pai(registro_pai):
    """Metadata sem chave (None) passa intacto e conta em `sem_pai`."""
    registro_pai[rc._chave_pai(METADATA_FILHO)] = "# pai completo"
    orfao = Document(page_content="filho órfão", metadata={})

    saida = rc._expandir_pais([orfao])

    assert saida[0] is orfao
    s = rc.ULTIMA_EXPANSAO
    assert s["sem_pai"] == 1
    assert s["expandidos"] == 0
    assert s["chave_divergente"] == 0


def test_ultima_expansao_prefixo_do_filho_nao_conta_divergente(registro_pai):
    """Filho já prefixado `[Tabela > Fonte]`: prefixo é removido ANTES do
    find — a expansão funciona e não vira chave divergente."""
    corpo = "# Bola de Fogo\nd8 de dano de fogo."
    registro_pai[rc._chave_pai(METADATA_FILHO)] = corpo
    filho = _filho("[Magias > Tormenta20 - Jogo do Ano]\n# Bola de Fogo")

    saida = rc._expandir_pais([filho])

    assert saida[0].page_content == (
        "[Magias > Tormenta20 - Jogo do Ano]\n" + corpo)
    s = rc.ULTIMA_EXPANSAO
    assert s["chave_divergente"] == 0
    assert s["expandidos"] == 1
    assert s["truncados"] == 0


def test_ultima_expansao_pai_que_cabe_nao_trunca(registro_pai):
    """Pai dentro do teto: conteúdo = prefixo + pai INTEIRO, truncados 0."""
    corpo = "# Bola de Fogo\n" + "corpo do registro. " * 100
    assert len(corpo) < rc.EXPANSAO_PAI_MAX
    registro_pai[rc._chave_pai(METADATA_FILHO)] = corpo
    filho = _filho("[Magias > Tormenta20 - Jogo do Ano]\n# Bola de Fogo")

    saida = rc._expandir_pais([filho])

    assert saida[0].page_content == (
        "[Magias > Tormenta20 - Jogo do Ano]\n" + corpo)
    s = rc.ULTIMA_EXPANSAO
    assert s["truncados"] == 0
    assert s["expandidos"] == 1


def test_ultima_expansao_janela_conta_truncado_e_invariante(registro_pai):
    """Janela usada -> truncados 1 (subconjunto de expandidos) e a soma
    dos baldes fecha com `entrada` (invariante da rodada)."""
    trecho = "Bola de Fogo causa d10 de dano por rodada."
    registro_pai[rc._chave_pai(METADATA_FILHO)] = "z" * 40_000 + trecho
    filho = _filho("[Magias > Tormenta20 - Jogo do Ano]\n" + trecho)

    rc._expandir_pais([filho])

    s = rc.ULTIMA_EXPANSAO
    assert s["truncados"] == 1
    assert s["expandidos"] == 1
    assert s["entrada"] == (s["expandidos"] + s["duplicados"]
                            + s["sem_pai"] + s["chave_divergente"])


def test_ultima_expansao_dedup_por_chave_conta_duplicado(registro_pai):
    """2 filhos do mesmo pai: 1º expandido, 2º contado como duplicado."""
    trecho_1 = "trecho do filho ranqueado primeiro"
    trecho_2 = "trecho do filho ranqueado depois"
    corpo = ("a" * 20_000 + trecho_1 + "b" * 12_000
             + trecho_2 + "c" * 12_000)
    registro_pai[rc._chave_pai(METADATA_FILHO)] = corpo
    filho_1 = _filho("[Magias > Tormenta20 - Jogo do Ano]\n" + trecho_1)
    filho_2 = _filho("[Magias > Tormenta20 - Jogo do Ano]\n" + trecho_2)

    rc._expandir_pais([filho_1, filho_2])

    s = rc.ULTIMA_EXPANSAO
    assert s["entrada"] == 2
    assert s["expandidos"] == 1
    assert s["duplicados"] == 1
    assert s["registro"] == 1
