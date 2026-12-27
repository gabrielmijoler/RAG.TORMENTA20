"""Exporta o contrato OpenAPI da API sem subir LLM, Qdrant nem Redis.

Uso: .venv/bin/python tools/exportar_contrato.py docs/openapi.json
"""
import json
import os
import sys
from types import ModuleType

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# o index real monta o RAG inteiro no import; o contrato só precisa das rotas do api.py
sys.modules["index"] = ModuleType("index")

import api

destino = sys.argv[1] if len(sys.argv) > 1 else "docs/openapi.json"
with open(destino, "w", encoding="utf-8") as arquivo:
    json.dump(api.app.openapi(), arquivo, ensure_ascii=False, indent=2)
print(f"contrato salvo em {destino}")
