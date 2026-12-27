"""Equivalências definidas pelo próprio livro: "Pontos de Mana (PM)" => PM = mana.

O embedding não liga "mana" a "PM" (o Pó Azul, que só diz "recupera 2d4 PM", ficou em
490º numa busca por "mana"). O livro define cada sigla uma vez, então os pares saem do
corpus sem lista escrita à mão. A pergunta é expandida com os termos que faltam, nos
dois sentidos, só na busca.
"""

import re

from .dicionario import chave_texto

_MAI = "A-ZÁÉÍÓÚÂÊÔÃÕÇ"
_RE_SIGLA = re.compile(
    rf"([{_MAI}][\wà-ú]+(?: (?:de|do|da|dos|das) [{_MAI}][\wà-ú]+| [{_MAI}][\wà-ú]+)*)\s*\(([A-Z]{{2,4}})\)")


def _frase_da_sigla(frase: str, sigla: str) -> str | None:
    """Menor final da frase cujas iniciais (sem de/do/da) formam a sigla: 'Limite de Pontos de Insanidade' + PI."""
    palavras = frase.split()
    for i in range(len(palavras) - 1, -1, -1):
        cauda = palavras[i:]
        iniciais = "".join(p[0] for p in cauda if p.lower() not in ("de", "do", "da", "dos", "das"))
        if iniciais == sigla:
            return " ".join(cauda)
    return None


def extrair(textos) -> tuple[frozenset[str], ...]:
    """Grupos de termos equivalentes, em minúsculas: {pm, pontos de mana, mana}."""
    grupos: dict[frozenset[str], None] = {}
    for texto in textos:
        for frase, sigla in _RE_SIGLA.findall(texto):
            curta = _frase_da_sigla(frase, sigla)
            if curta is None:
                continue
            termos = {sigla.lower(), curta.lower()}
            if curta.lower().startswith("pontos de "):   # "pontos de mana" => "mana"
                termos.add(curta.lower().split(" de ", 1)[1])
            grupos[frozenset(termos)] = None
    return tuple(grupos)


def _sigla(grupo) -> str:
    """A sigla do grupo: as iniciais da frase mais longa (pm de 'pontos de mana')."""
    frase = max(grupo, key=len)
    return "".join(p[0] for p in frase.split() if p not in ("de", "do", "da", "dos", "das"))


def expandir(consulta: str, grupos) -> str:
    norma = f" {chave_texto(consulta)} "
    extras: list[str] = []
    for grupo in grupos:
        if not any(f" {chave_texto(t)} " in norma for t in grupo):
            continue
        faltam = [t for t in grupo if f" {chave_texto(t)} " not in norma]
        sigla = _sigla(grupo)
        # sigla, palavra solta, frase
        for termo in sorted(faltam, key=lambda t: (t != sigla, " " in t)):
            forma = termo.upper() if termo == sigla else termo
            if forma not in extras:
                extras.append(forma)
    return f"{consulta} {' '.join(extras)}" if extras else consulta
