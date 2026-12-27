"""Map-reduce da resposta: o LLM da síntese não aguenta 20+ trechos de uma vez.

Cada camada (tabela) vira uma chamada curta que escolhe o que serve; a síntese final
recebe só esses resumos, que mantêm a citação [Tabela > Fonte] do registro.
`resumir` é injetado (o chat passa a cadeia do LLM), então isto roda e testa sem LLM.
"""

import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

from langchain_core.documents import Document

# shortcut: threads fixas em 4, o free tier limita ~40 RPM; reduza se der 429 em série.
MAX_PARALELO = 4
SEM_RESPOSTA = "nenhum serve"
_RE_CITACAO = re.compile(r"\[([^\]>\[]+) > ([^\]]+)\]")


def pedido_da_camada(pergunta: str, tabela: str, criterio: str = "mais ajudam nessa pergunta") -> str:
    return (f"Pergunta do jogador: {pergunta}\nCamada: {tabela}.\n"
            f"Dos registros do contexto, escolha no máximo 3 cujo TEXTO traz {criterio}, e diga "
            "em uma linha cada o efeito ou número que está no texto, com a citação "
            "[Tabela > Fonte] copiada do registro. Uma linha por registro, sem inventar nada fora "
            f"do contexto. Se nenhum serve, responda só: {SEM_RESPOSTA}.")


def agrupar(docs) -> dict[str, list]:
    grupos: dict[str, list] = defaultdict(list)
    for doc in docs:
        grupos[doc.metadata.get("Tabela") or "Outros"].append(doc)
    return dict(grupos)


def _linhas_validas(texto: str, lote) -> list[str]:
    """Só as linhas cuja citação existe no lote: o LLM troca a tabela do registro."""
    validas = {(d.metadata.get("Tabela", "").lower(), d.metadata.get("Fonte", "").lower()) for d in lote}
    saida = []
    for linha in texto.splitlines():
        citacoes = _RE_CITACAO.findall(linha)
        if citacoes and all((t.strip().lower(), f.strip().lower()) in validas for t, f in citacoes):
            saida.append(linha.strip().lstrip("-*• ").strip())
    return saida


def resumos_por_camada(docs, pergunta: str, resumir, criterio: str = "mais ajudam nessa pergunta"
                       ) -> dict[str, list[str]]:
    """tabela -> linhas resumidas e validadas; camada sem nada útil fica de fora."""
    grupos = agrupar(docs)

    def um(item):
        tabela, lote = item
        texto = resumir(pedido_da_camada(pergunta, tabela, criterio), lote) or ""
        return tabela, ([] if SEM_RESPOSTA in texto.lower() else _linhas_validas(texto, lote))

    with ThreadPoolExecutor(max_workers=MAX_PARALELO) as pool:
        return {t: linhas for t, linhas in pool.map(um, grupos.items()) if linhas}
