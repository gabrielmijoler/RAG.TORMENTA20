"""API HTTP: rotas, sessões isoladas por X-Sessao e o fluxo escolher_tabela -> reenvio.

O index.py real sobe LLM e Qdrant no import; aqui ele é trocado por um módulo falso
com o mesmo contrato (processar/importar_estado/exportar_estado...).
"""
import sys
from types import ModuleType

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient


class RedisFalso:
    def __init__(self):
        self.dados = {}

    def get(self, chave):
        return self.dados.get(chave)

    def set(self, chave, valor, ex=None):
        self.dados[chave] = valor

    def incr(self, chave):
        self.dados[chave] = self.dados.get(chave, 0) + 1
        return self.dados[chave]

    def expire(self, chave, segundos):
        pass

    def ping(self):
        return True


def _index_falso() -> ModuleType:
    idx = ModuleType("index")
    idx.V2_LIGADO = False
    idx.SINAIS_LIGADO = False
    idx.chat_history = []

    def importar_estado(estado):
        idx.chat_history[:] = estado["chat_history"] if estado else []

    def processar(entrada, tabela=None, interativo=True):
        assert interativo is False   # a API nunca pode cair num input()
        if entrada == "sem nome" and tabela is None:
            return {"tipo": "escolher_tabela", "opcoes": [{"tabela": "Magias", "trechos": 3}]}
        idx.chat_history.append(entrada)
        return {"tipo": "resposta", "resposta": f"{entrada}|{tabela}|{len(idx.chat_history)}",
                "ground": "ground: 100%"}

    idx.importar_estado = importar_estado
    idx.exportar_estado = lambda: {"chat_history": list(idx.chat_history)}
    idx.processar = processar
    idx.nova_sessao = lambda: idx.chat_history.clear()
    return idx


@pytest.fixture
def cliente(monkeypatch):
    monkeypatch.setitem(sys.modules, "index", _index_falso())
    monkeypatch.delitem(sys.modules, "api", raising=False)
    import api
    monkeypatch.setattr(api, "banco", RedisFalso())
    return TestClient(api.app)


def perguntar(cliente, sessao, texto, tabela=None):
    return cliente.post("/perguntar", headers={"X-Sessao": sessao},
                        json={"texto": texto, "tabela": tabela}).json()


def test_sessoes_nao_misturam_historico(cliente):
    assert perguntar(cliente, "a", "p1")["resposta"] == "p1|None|1"
    assert perguntar(cliente, "a", "p2")["resposta"] == "p2|None|2"
    assert perguntar(cliente, "b", "p1")["resposta"] == "p1|None|1"


def test_escolher_tabela_e_reenvio(cliente):
    r = perguntar(cliente, "a", "sem nome")
    assert r["tipo"] == "escolher_tabela" and r["opcoes"][0]["tabela"] == "Magias"
    assert perguntar(cliente, "a", "sem nome", "Magias")["resposta"] == "sem nome|Magias|1"


def test_novo_zera_a_sessao(cliente):
    perguntar(cliente, "a", "p1")
    assert cliente.post("/novo", headers={"X-Sessao": "a"}).json() == {"tipo": "novo"}
    assert perguntar(cliente, "a", "p2")["resposta"] == "p2|None|1"


def test_validacao(cliente):
    assert cliente.post("/perguntar", json={"texto": "oi"}).status_code == 400   # sem X-Sessao
    assert cliente.post("/perguntar", headers={"X-Sessao": "a"}, json={"texto": ""}).status_code == 422
    assert cliente.get("/ficha", headers={"X-Sessao": "a"}).status_code == 404   # v1
    assert cliente.get("/saude").json() == {"ok": True}


def _preflight(cliente, origem):
    return cliente.options("/perguntar", headers={
        "Origin": origem, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type,x-sessao"})


def test_cors_libera_so_o_site(cliente):
    ok = _preflight(cliente, "https://a-tormenta.vercel.app")
    assert ok.headers.get("access-control-allow-origin") == "https://a-tormenta.vercel.app"
    assert "access-control-allow-origin" not in _preflight(cliente, "https://evil.example").headers


def test_limite_por_minuto(cliente):
    import api
    for _ in range(api.LIMITE_POR_MIN):
        assert cliente.post("/perguntar", headers={"X-Sessao": "a"},
                            json={"texto": "p"}).status_code == 200
    r = cliente.post("/perguntar", headers={"X-Sessao": "a"}, json={"texto": "p"})
    assert r.status_code == 429 and r.headers["retry-after"]


def test_resposta_sem_campos_nulos(cliente):
    r = perguntar(cliente, "a", "sem nome")
    assert set(r) == {"tipo", "opcoes"}
