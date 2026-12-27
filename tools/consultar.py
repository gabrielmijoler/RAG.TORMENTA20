"""Consulta direta ao índice de Tormenta 20 (Qdrant + BM25 + reranker), sem LLM de resposta.

Uso (da raiz):
  .venv/bin/python tools/consultar.py "quais os poderes do deus Arsenal?"
  .venv/bin/python tools/consultar.py "custo de melhorias" --tabela "Melhorias de Item" --chars 600
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import rag_core


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("pergunta")
    ap.add_argument("--tabela", help="restringe a busca a uma tabela do corpus")
    ap.add_argument("--chars", type=int, default=500, help="caracteres de cada trecho")
    args = ap.parse_args(argv)

    conexao = rag_core.escolher_conexao_qdrant()
    if not conexao.get("url"):
        sys.exit("abortado: Qdrant servidor indisponível (caiu no índice local antigo)")
    retriever = rag_core.montar_retriever(rag_core.montar_chunks(verbose=False),
                                          conexao=conexao, verbose=False)
    filtros = {"Tabela": args.tabela} if args.tabela else None
    docs = rag_core.recuperar(retriever, args.pergunta, filtros=filtros)
    print(f"\n{len(docs)} trechos\n")
    for i, d in enumerate(docs, 1):
        m = d.metadata
        print(f"[{i}] {m.get('Tabela')} > {m.get('Nome')} ({m.get('Fonte')}) "
              f"score={m.get('relevance_score')}\n{d.page_content[:args.chars]}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
