from rag_v2.ranqueio import _dano_esperado, ranquear_fisico


def test_dano_esperado_conta_o_critico():
    assert _dano_esperado("1d8", "20") == 4.5 * (1 + 0.05)        # ameaça 20, x2
    assert _dano_esperado("2d6", "19/x3") == 7 * (1 + 0.10 * 2)   # ameaça 19, x3
    assert _dano_esperado("4d4", "x2") == 10 * 1.05


def test_dano_misto_ou_ilegivel_e_ignorado():
    assert _dano_esperado("1d6 (corpo a corpo) ou 2d6 (à distância)", "19") is None
    assert _dano_esperado("—", "20") is None


def test_ranqueia_raca_por_forca_e_arma_por_dano_esperado():
    def bloco(export, elementos):
        return {"arquivo": "x.ts", "export": export, "elementos": elementos}
    dados = {"tabelas": [
        bloco("racas", [
            {"name": "Anão", "attributeModifiers": [{"attribute": "con", "modifier": 2}]},
            {"name": "Ogro", "attributeModifiers": [{"attribute": "for", "modifier": 3}]},
            {"name": "Orc", "attributeModifiers": [{"attribute": "for", "modifier": 2}]}]),
        bloco("armas", [
            {"name": "Adaga", "purpose": "Corpo a Corpo", "damage": "1d4", "critical": "19"},
            {"name": "Marrão", "purpose": "Corpo a Corpo", "damage": "4d4", "critical": "x2"},
            {"name": "Arco", "purpose": "Ataque à Distância", "damage": "1d12", "critical": "x3"}])]}
    import rag_core
    original = rag_core._rotulo_tabela
    rag_core._rotulo_tabela = lambda arq, exp: {"racas": "Raças", "armas": "Armas"}[exp]
    try:
        escolhas = ranquear_fisico(dados)
    finally:
        rag_core._rotulo_tabela = original
    assert [e.nome for e in escolhas if e.tabela == "Raças"] == ["Ogro", "Orc"]
    assert [e.nome for e in escolhas if e.tabela == "Armas"] == ["Marrão", "Adaga"]
