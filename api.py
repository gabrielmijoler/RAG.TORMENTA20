"""API HTTP do RAG para o front. Rode: uvicorn api:app --port 8000 --workers 1

Cada conversa é identificada pelo cabeçalho `X-Sessao` (um uuid gerado pelo front).
O pipeline do index.py usa globais (llm, histórico, ficha), então cada requisição
troca o estado global pelo da sessão guardada no Redis, sob um lock: um turno por vez.
Contrato para o front: docs/API_FRONT.md e /docs (Swagger).
"""
import os
import pickle
import threading
import time
from contextlib import contextmanager
from typing import Annotated, Literal

import redis
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

import index

SESSAO_TTL_S = int(os.environ.get("SESSAO_TTL_S", str(7 * 24 * 3600)))
LIMITE_POR_MIN = int(os.environ.get("LIMITE_POR_MIN", "10"))
ORIGENS = [o.strip() for o in os.environ.get(
    "FRONT_ORIGEM", "https://a-tormenta.vercel.app,http://localhost:3000").split(",") if o.strip()]
banco = redis.Redis.from_url(os.environ.get("REDIS_URL", "redis://localhost:6380/0"))
# o llm é um objeto único que o com_fallback troca de modelo: dois turnos ao mesmo tempo se atropelariam
LOCK = threading.Lock()

app = FastAPI(
    title="RAG Tormenta 20",
    version="1.0.0",
    description=(
        "Chat de regras de Tormenta 20 com respostas citando o livro.\n\n"
        "Toda rota (menos `/saude`) exige o cabeçalho **`X-Sessao`**: um uuid v4 gerado pelo "
        "front e guardado no `localStorage`. Ele identifica a conversa; o histórico fica no "
        "servidor por 7 dias.\n\n"
        "Uma pergunta leva de 5 a 30 s. Leia o campo `tipo` da resposta para saber o que mostrar. "
        "Guia completo: `docs/API_FRONT.md`."
    ),
)
# CORS barra outros sites no navegador; não barra curl/scripts (para isso há o limite por IP)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ORIGENS,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-Sessao"],
    max_age=600,
)


# ---------- modelos (viram o contrato no Swagger) ----------
class Pergunta(BaseModel):
    texto: str = Field(min_length=1, max_length=2000, description="O que o jogador digitou.",
                       examples=["Qual a CD de Bola de Fogo?"])
    tabela: str | None = Field(
        default=None, max_length=200,
        description="Só ao reenviar após `tipo=escolher_tabela`: o `tabela` da opção clicada.",
        examples=[None])


class Feedback(BaseModel):
    valor: Literal["errado", "parcial"] = Field(description="Avaliação da última resposta.")
    faltou: str | None = Field(default=None, max_length=2000,
                               description="Opcional: o que faltou ou estava errado.")


class Texto(BaseModel):
    texto: str = Field(default="", max_length=2000)


class Opcao(BaseModel):
    tabela: str = Field(examples=["Magias"])
    trechos: int = Field(description="Quantos trechos relevantes há nessa área.", examples=[7])


class Turno(BaseModel):
    """Resposta de toda rota. O front decide o que mostrar pelo `tipo`."""
    tipo: Literal["resposta", "saudacao", "escolher_tabela", "feedback_registrado",
                  "feedback_repetido", "arquivado", "erro", "novo", "ficha"] = Field(
        description=(
            "`resposta`: mostrar `resposta` (markdown) e `ground`. "
            "`saudacao`: mostrar `resposta`. "
            "`escolher_tabela`: mostrar `opcoes` como botões e reenviar a MESMA pergunta com `tabela`. "
            "`feedback_registrado`/`feedback_repetido`: a mensagem era uma avaliação, não pergunta. "
            "`arquivado`: sessão salva (`resumo`). `erro`: mostrar `mensagem`. "
            "`novo`: conversa zerada. `ficha`: mostrar `ficha` (e `erros`, se houver)."))
    resposta: str | None = Field(default=None, description="Markdown; citações no formato `[Tabela > Fonte]`.")
    ground: str | None = Field(default=None, description="Quanto da resposta está citado no livro.",
                               examples=["ground: 100% (1/1 citações no contexto)"])
    recomendacao: str | None = Field(default=None, description="Lista de poderes recomendados, quando houver.")
    opcoes: list[Opcao] | None = None
    mensagem: str | None = None
    valor: str | None = None
    resumo: dict | None = None
    ficha: str | None = None
    erros: list[str] | None = None


class Erro(BaseModel):
    detail: str | list


ERROS = {400: {"model": Erro, "description": "Falta o cabeçalho X-Sessao."},
         422: {"description": "Corpo inválido (campo vazio, grande demais, valor fora da lista)."}}
LIMITE = {429: {"model": Erro, "description": "Limite por minuto excedido; ver `Retry-After`."}}
DESLIGADO = {404: {"model": Erro, "description": "Recurso desligado neste servidor."}}

SessaoId = Annotated[str, Header(
    alias="X-Sessao", description="uuid v4 da conversa, gerado pelo front.",
    examples=["3f1c2b9e-7d4a-4c1e-9b8f-2a6d5e4c3b21"])]


# ---------- infraestrutura ----------
def limitar(request: Request) -> None:
    """Rotas que chamam LLM: no máximo LIMITE_POR_MIN por IP por minuto."""
    # shortcut: limite por IP é contornável com vários IPs; trocar por login se o abuso aparecer
    ip = request.client.host if request.client else "?"
    chave = f"limite:{ip}:{int(time.time() // 60)}"
    n = banco.incr(chave)
    if n == 1:
        banco.expire(chave, 60)
    if n > LIMITE_POR_MIN:
        raise HTTPException(429, "Muitas perguntas seguidas. Espere um minuto.",
                            headers={"Retry-After": str(60 - int(time.time()) % 60)})


@contextmanager
def na_sessao(sessao_id: str):
    """Carrega a sessão do Redis no index, roda o turno e grava de volta."""
    if not sessao_id or len(sessao_id) > 64:
        raise HTTPException(400, "cabeçalho X-Sessao obrigatório (até 64 caracteres)")
    chave = f"sessao:{sessao_id}"
    with LOCK:
        bruto = banco.get(chave)
        # shortcut: pickle só é seguro com o Redis restrito a 127.0.0.1/rede do compose; trocar por JSON se ele for exposto
        index.importar_estado(pickle.loads(bruto) if bruto else None)
        yield
        banco.set(chave, pickle.dumps(index.exportar_estado()), ex=SESSAO_TTL_S)


# ---------- rotas ----------
@app.get("/saude", summary="Servidor no ar", tags=["infra"])
def saude() -> dict:
    banco.ping()
    return {"ok": True}


@app.post("/perguntar", response_model=Turno, response_model_exclude_none=True,
          summary="Envia uma mensagem do jogador", tags=["chat"],
          responses={**ERROS, **LIMITE}, dependencies=[Depends(limitar)])
def perguntar(corpo: Pergunta, x_sessao: SessaoId = "") -> dict:
    """Pergunta de regra, saudação ou avaliação em texto livre ("deu certo").
    Demora de 5 a 30 s. Se vier `tipo=escolher_tabela`, reenvie o mesmo `texto` com `tabela`."""
    with na_sessao(x_sessao):
        return index.processar(corpo.texto.strip(), tabela=corpo.tabela, interativo=False)


@app.post("/novo", response_model=Turno, response_model_exclude_none=True,
          summary="Começa uma conversa nova", tags=["chat"], responses=ERROS)
def novo(x_sessao: SessaoId = "") -> dict:
    """Apaga histórico, ficha e filtros desta sessão. O front pode manter o mesmo X-Sessao."""
    with na_sessao(x_sessao):
        index.nova_sessao()
    return {"tipo": "novo"}


@app.post("/feedback", response_model=Turno, response_model_exclude_none=True,
          summary="Avalia a última resposta", tags=["chat"], responses={**ERROS, **DESLIGADO})
def feedback(corpo: Feedback, x_sessao: SessaoId = "") -> dict:
    """Botões "errado" e "parcial" abaixo da última resposta."""
    if not index.SINAIS_LIGADO:
        raise HTTPException(404, "feedback desligado (SINAIS=1 liga)")
    with na_sessao(x_sessao):
        return index.tratar_feedback(corpo.valor, corpo.faltou, interativo=False)


@app.get("/ficha", response_model=Turno, response_model_exclude_none=True,
         summary="Mostra a ficha do personagem", tags=["ficha"], responses={**ERROS, **DESLIGADO})
def ver_ficha(x_sessao: SessaoId = "") -> dict:
    """Classe, raça, nível e itens que o chat entendeu da conversa."""
    if not index.V2_LIGADO:
        raise HTTPException(404, "ficha só existe na v2 (ARQUITETURA=v2)")
    with na_sessao(x_sessao):
        return {"tipo": "ficha", "ficha": index.sessao.descrever()}


@app.post("/ficha", response_model=Turno, response_model_exclude_none=True,
          summary="Corrige a ficha do personagem", tags=["ficha"], responses={**ERROS, **DESLIGADO})
def corrigir_ficha(corpo: Texto, x_sessao: SessaoId = "") -> dict:
    """`texto` no formato `campo=valor`, ex.: `classe=Arcanista nivel=5`."""
    if not index.V2_LIGADO:
        raise HTTPException(404, "ficha só existe na v2 (ARQUITETURA=v2)")
    with na_sessao(x_sessao):
        erros = index.sessao.corrigir(corpo.texto) if corpo.texto.strip() else []
        return {"tipo": "ficha", "ficha": index.sessao.descrever(), "erros": erros}


@app.post("/salvar", response_model=Turno, response_model_exclude_none=True,
          summary="Arquiva a sessão de jogo", tags=["chat"],
          responses={**ERROS, **LIMITE}, dependencies=[Depends(limitar)])
def salvar(corpo: Texto, x_sessao: SessaoId = "") -> dict:
    """Resume a conversa e guarda na memória longa. `texto`: relato opcional da sessão."""
    relato = corpo.texto.strip() or "Sessão arquivada manualmente pelo mestre."
    with na_sessao(x_sessao):
        return index.arquivar_sessao(
            index.relato_com_ficha(relato) if index.V2_LIGADO else relato, "manual")
