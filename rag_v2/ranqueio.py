"""Escolhas calculadas pelo código a partir dos campos do registro (sem busca, sem LLM).

Busca semântica não sabe somar: "maior bônus de Força" e "maior dano esperado" saem
dos campos `attributeModifiers`, `damage` e `critical`. Classes não têm campo de
combate comparável, então ficam com a busca.
shortcut: arma de dano misto ("1d6 (corpo a corpo) ou 2d6 (à distância)") é ignorada,
e a empunhadura não entra na conta. Trate quando a lista ficar curta.
"""

import re
from dataclasses import dataclass

import rag_core

from .dicionario import prioridade_fonte

TOP = 3
_RE_DADO = re.compile(r"(\d+)d(\d+)")
_RE_AMEACA = re.compile(r"^\s*(\d+)")
_RE_MULT = re.compile(r"x(\d+)")


@dataclass(frozen=True)
class Escolha:
    tabela: str
    nome: str
    fonte: str
    valor: float
    detalhe: str


def _dano_esperado(dano: str, critico: str) -> float | None:
    """Dano médio por ataque contando o crítico; None se o texto não for uma conta simples."""
    if "(" in dano:
        return None
    dados = [int(n) * (int(f) + 1) / 2 for n, f in _RE_DADO.findall(dano)]
    if not dados:
        return None
    ameaca = _RE_AMEACA.match(critico)
    mult = _RE_MULT.search(critico)
    chance = (21 - (int(ameaca.group(1)) if ameaca else 20)) / 20
    return max(dados) * (1 + chance * ((int(mult.group(1)) if mult else 2) - 1))


def _forca(reg: dict) -> int:
    mods = reg.get("attributeModifiers") or []
    return sum(m.get("modifier") or 0 for m in mods
               if isinstance(m, dict) and m.get("attribute") == "for")


def _melhores(escolhas: list[Escolha]) -> tuple[Escolha, ...]:
    # empate: fonte de maior prioridade primeiro, depois ordem alfabética (estável)
    ordem = sorted(escolhas, key=lambda e: (-e.valor, prioridade_fonte(e.fonte), e.nome))
    return tuple(ordem[:TOP])


def ranquear_fisico(dados: dict) -> tuple[Escolha, ...]:
    racas: list[Escolha] = []
    armas: list[Escolha] = []
    for bloco in dados["tabelas"]:
        tabela = rag_core._rotulo_tabela(bloco["arquivo"], bloco["export"])
        for reg in bloco["elementos"]:
            nome = rag_core._nome_do_registro(reg)
            if not nome:
                continue
            fonte = rag_core._fonte_do_registro(reg)
            if tabela == "Raças" and _forca(reg) > 0:
                racas.append(Escolha(tabela, nome, fonte, _forca(reg), f"+{_forca(reg)} em Força"))
            elif tabela == "Armas" and reg.get("purpose") == "Corpo a Corpo":
                valor = _dano_esperado(str(reg.get("damage", "")), str(reg.get("critical", "")))
                if valor:
                    armas.append(Escolha(tabela, nome, fonte, valor,
                                         f"dano {reg['damage']}, crítico {reg.get('critical')}, "
                                         f"dano médio esperado {valor:.1f}".replace(".", ",")))
    return _melhores(racas) + _melhores(armas)
