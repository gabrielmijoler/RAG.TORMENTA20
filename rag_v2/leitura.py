"""Leitura: junta dicionário, ligador, restrições, tipo, necessidades e orçamento.

A confiança decide quanto da v1 continua rodando (opção C, Ponto 1):
alta → pula reformulação e tradução por LLM; média → só a tradução;
baixa → v1 completa, com o top-12 de sempre.

Com a `Sessao` do chat, a leitura também resolve referências pelo foco
("e a CD dela?" → a última entidade discutida) e herda a ficha em perguntas
em primeira pessoa ("isso combina comigo?").
"""

import re
from dataclasses import replace

from . import ficha_texto
from .camadas import camadas as ler_camadas
from .dicionario import Dicionario, chave_texto
from .ligador import PALAVRAS_COMUNS, ambigua, ligar, refinar_por_restricoes
from .necessidades import gerar
from .objetivo import objetivo as ler_objetivo
from .orcamento import calcular
from .poderes import (
    escolher_para_contexto,
    escrever_recomendacao,
    listar,
    recomendar,
    tema_da_pergunta,
)
from .requisitos import Ficha as FichaBuild
from .restricoes import extrair_restricoes
from .sessao import Sessao, precisa_de_foco, primeira_pessoa
from .tipo import classificar
from .tipos import Leitura, Ligacao, Necessidade, PoderAvaliado, Restricoes

# Aproximada abaixo disso não sustenta confiança alta (Ponto 1).
SCORE_CONFIANCA_ALTA = 0.85
LLM_POR_CONFIANCA = {"alta": "nenhum", "media": "traducao", "baixa": "completo"}


def _confianca(tipo: str, ligacoes: tuple[Ligacao, ...]) -> tuple[str, tuple[str, ...]]:
    if tipo == "lista":
        return "media", ("pergunta em camadas (tabela x efeito)",)
    if tipo in ("sem_nome", "fora_de_escopo"):
        return "baixa", (f"tipo {tipo}",)
    comuns = [lig.trecho for lig in ligacoes if chave_texto(lig.trecho) in PALAVRAS_COMUNS]
    if comuns:
        return "baixa", ("ligado só por palavra comum: " + ", ".join(comuns),)

    motivos = []
    # Empate sem desempate não derruba a leitura: a política traz todas as
    # alternativas como necessidades (cada uma com vaga), só tira a confiança alta.
    empates = [lig.trecho for lig in ligacoes if ambigua(lig)]
    if empates:
        motivos.append("empate sem desempate (traz todas): " + ", ".join(empates))
    foco = [lig.trecho for lig in ligacoes if lig.tipo == "foco"]
    if foco:
        motivos.append("referência resolvida pelo foco da sessão: " + ", ".join(foco))
    fracas = [lig for lig in ligacoes
              if lig.tipo == "aproximada" and lig.score < SCORE_CONFIANCA_ALTA]
    if fracas:
        motivos.append("aproximada abaixo de 0,85: " + ", ".join(
            f"{lig.trecho} ({lig.score:.2f})" for lig in fracas))
    if not any(lig.tipo in ("exata", "apelido", "foco") for lig in ligacoes):
        motivos.append("só ligações aproximadas")
    if motivos:
        return "media", tuple(motivos)
    return "alta", ("todas as ligações exatas e sem empate",)


def _resolver_foco(texto: str, sessao: Sessao) -> tuple[str, Ligacao]:
    """'e a CD dela?' + foco Teia -> ('e a CD dela? (Teia)', ligação tipo foco)."""
    nome = sessao.foco.sub or sessao.foco.nome
    resolvido = f"{texto.rstrip()} ({nome})"
    inicio = len(resolvido) - len(nome) - 1
    return resolvido, Ligacao(nome, inicio, inicio + len(nome), sessao.foco, 1.0, "foco")


def _herdar_ficha(restricoes: Restricoes, sessao: Sessao) -> Restricoes:
    ficha = sessao.ficha
    return replace(
        restricoes,
        classes=restricoes.classes or ((ficha.classe,) if ficha.classe else ()),
        racas=restricoes.racas or ((ficha.raca,) if ficha.raca else ()),
        nivel=restricoes.nivel if restricoes.nivel is not None else ficha.nivel,
    )


_RE_PEDE_PODER = re.compile(r"\bpoder(?:es)?\b")


def _poderes_da_classe(texto: str, restricoes: Restricoes, dicionario: Dicionario,
                       sessao: Sessao | None) -> tuple[tuple[PoderAvaliado, ...], list[Necessidade], str]:
    """'Qual poder pegar?': avalia TODOS os poderes da classe contra a ficha (não por busca)."""
    if not (restricoes.classes and restricoes.nivel is not None
            and _RE_PEDE_PODER.search(chave_texto(texto))):
        return (), [], ""
    classe = restricoes.classes[0]
    if dicionario.catalogo.tabela_de_poderes(classe) is None:
        return (), [], ""
    extra = ficha_texto.extrair(texto)
    guardada = sessao.ficha if sessao is not None else None
    ficha = FichaBuild(
        classe=classe, nivel=restricoes.nivel,
        atributos={**(guardada.atributos if guardada else {}), **extra["atributos"]},
        oficios=(guardada.oficios if guardada else set()) | extra["oficios"],
        todos_oficios=bool(guardada and guardada.todos_oficios) or extra["todos_oficios"],
        pericias=(guardada.pericias if guardada else set()) | extra["pericias"],
        raca=restricoes.racas[0] if restricoes.racas else None,
        devoto=extra["devoto"] or (guardada.devoto if guardada else None))
    avaliados = listar(dicionario.catalogo, classe, ficha, tema_da_pergunta(texto, classe))
    necessidades = [
        Necessidade(f"poder {p.nome} (elegível: {p.status})", p.tabela, p.nome, registro=p.nome)
        for p in escolher_para_contexto(avaliados)]
    recomendacao = escrever_recomendacao(
        recomendar(avaliados), avaliados, ficha,
        dicionario.catalogo.niveis_com_poder(classe, restricoes.nivel))
    return tuple(avaliados), necessidades, recomendacao


def ler(texto: str, dicionario: Dicionario, sessao: Sessao | None = None) -> Leitura:
    ligacoes = ligar(texto, dicionario)
    texto_lido, resolvido = texto, None
    if sessao is not None and not ligacoes and sessao.foco and precisa_de_foco(texto):
        resolvido, ligacao_foco = _resolver_foco(texto, sessao)
        texto_lido, ligacoes = resolvido, (ligacao_foco,)

    restricoes = extrair_restricoes(texto_lido, ligacoes)
    extras = []
    pede_poder = bool(_RE_PEDE_PODER.search(chave_texto(texto)))
    if sessao is not None and not sessao.ficha.vazia() and (primeira_pessoa(texto) or pede_poder):
        restricoes = _herdar_ficha(restricoes, sessao)
        extras.append(f"ficha da sessão herdada: {sessao.ficha.resumo()}")
    ligacoes = refinar_por_restricoes(ligacoes, restricoes)
    tipo = classificar(texto_lido, ligacoes, restricoes)
    pedido = ler_camadas(texto_lido, dicionario.tabelas) if not ligacoes else None
    if pedido and tipo in ("sem_nome", "fora_de_escopo"):
        tipo = "lista"
    camadas_objetivo, recomendacao_objetivo = (
        ler_objetivo(texto_lido, dicionario) if not ligacoes and tipo == "sem_nome" else ((), ""))
    if camadas_objetivo:
        tipo = "build"
    necessidades = camadas_objetivo or gerar(ligacoes, restricoes, tipo, dicionario.tabelas)
    if tipo == "lista":
        necessidades = tuple(Necessidade(s, pedido.tabela, pedido.tabela) for s in pedido.subconsultas)
    poderes, extras_poder, recomendacao = _poderes_da_classe(texto_lido, restricoes, dicionario, sessao)
    ja_pedidos = {(n.tabela_alvo, n.registro) for n in necessidades}
    necessidades = necessidades + tuple(n for n in extras_poder
                                        if (n.tabela_alvo, n.registro) not in ja_pedidos)
    confianca, motivos = _confianca(tipo, ligacoes)
    motivos = motivos + tuple(extras)
    return Leitura(
        texto_original=texto,
        ligacoes=ligacoes,
        restricoes=restricoes,
        tipo=tipo,
        necessidades=necessidades,
        k=calcular(tipo, necessidades, confianca, pedido.quantidade if tipo == "lista" else None),
        confianca=confianca,
        motivos=motivos,
        usar_llm=LLM_POR_CONFIANCA[confianca],
        texto_resolvido=resolvido,
        poderes=poderes,
        recomendacao=recomendacao or recomendacao_objetivo,
        objetivo=bool(camadas_objetivo),
        escolhas=dicionario.fisico if camadas_objetivo else (),
        camadas=pedido if tipo == "lista" else None,
    )
