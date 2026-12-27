"""Nucleo compartilhado do RAG de Tormenta 20.

`index.py` (pipeline de producao) e `avaliar.py` (suite de
avaliacao) importam daqui para garantir que o eval meca EXATAMENTE o mesmo
pipeline que o script usa — se a pilha de busca divergir, o eval passa a
medir outra coisa em silencio.

O core (LLM com fallback, busca hibrida BM25+vetorial+rerank e conexao
Qdrant) foi herdado do projeto RAG-MTC e mantido identico. O que e
especifico de dominio (prompts, ingestao, colecoes) esta isolado abaixo.
"""

import json
from multiprocessing.resource_sharer import stop
import os
import re
import shutil
import subprocess
import time
import unicodedata
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from typing import Any

# Proteção de CPU: limita threads de BLAS/OpenMP ANTES de carregar
# torch/numpy/onnxruntime (embeddings + FlashRank). Precisa vir aqui, antes
# dos imports de ML — libs leem essas variáveis na inicialização.
os.environ["OMP_NUM_THREADS"] = "2"
os.environ["MKL_NUM_THREADS"] = "2"
os.environ["OPENBLAS_NUM_THREADS"] = "2"

from dotenv import load_dotenv
from langchain_classic.chains import create_retrieval_chain
from langchain_classic.chains.combine_documents import create_stuff_documents_chain
from langchain_classic.retrievers import EnsembleRetriever
from langchain_classic.retrievers.contextual_compression import (
    ContextualCompressionRetriever,
)
from langchain_cohere import CohereRerank
from langchain_community.document_compressors import FlashrankRerank
from langchain_community.retrievers import BM25Retriever
from langchain_core.documents import BaseDocumentCompressor, Document
from langchain_core.embeddings import Embeddings
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.outputs import ChatResult
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.retrievers import BaseRetriever
from langchain_huggingface import HuggingFaceEmbeddings
from langchain_openai import ChatOpenAI
from langchain_qdrant import QdrantVectorStore
from langchain_text_splitters import RecursiveCharacterTextSplitter
from openai import APIError
from pydantic import Field, PrivateAttr
from qdrant_client import QdrantClient
from qdrant_client.http import models
from qdrant_client.http.exceptions import UnexpectedResponse

load_dotenv(override=True)

# ONNX Runtime (FlashRank) ignora OMP_NUM_THREADS: ele tem threadpool proprio
# e usa todos os cores. O wrapper limita a sessao a 2 threads quando o chamador
# nao passa opcoes — o flashrank chama ort.InferenceSession(caminho) sem
# sess_options (flashrank/Ranker.py:68); quem passa sess_options proprio e
# respeitado. Flag _ORT_LIMITADO documenta que a protecao esta ativa.
_ORT_LIMITADO = False
try:
    import onnxruntime as _ort
except ImportError:  # pragma: sem cover — dependencia opcional do flashrank
    _ort = None
if _ort is not None:
    _ORT_SESSION_ORIGINAL = _ort.InferenceSession

    def _inference_session_com_limite(*args, **kwargs):
        configurado = kwargs.get("sess_options") if len(args) < 2 else args[1]
        if configurado is None:
            opcoes = _ort.SessionOptions()
            opcoes.intra_op_num_threads = 2
            opcoes.inter_op_num_threads = 1
            if len(args) >= 2:
                args = (*args[:1], opcoes, *args[2:])
            else:
                kwargs["sess_options"] = opcoes
        return _ORT_SESSION_ORIGINAL(*args, **kwargs)

    _ort.InferenceSession = _inference_session_com_limite
    _ORT_LIMITADO = True

# ---------------------------------------------------------------------------
# Configuracao
# ---------------------------------------------------------------------------
# Ingestao: fontes .ts VIVAS do app aTormenta (repositorio irmão em
# Documentos/). Os .ts sao a fonte da verdade do app — nada e convertido para
# .md nem copiado: o extrator Node le os exports direto de lá a cada ingestao.
RAIZ_PROJETO = os.path.dirname(os.path.abspath(__file__))
PASTA_DADOS = os.path.normpath(os.path.join(RAIZ_PROJETO, "..", "aTormenta", "data"))
FERRAMENTA_TS = os.path.join(RAIZ_PROJETO, "tools", "ts_para_registros.mjs")

CHUNK_SIZE = 900
CHUNK_OVERLAP = 120

# Teto do pai na expansão parent-child. O pai é o registro único (1 magia,
# poder, item...): 95% cabem inteiros em 6.000 chars; só ~213 passam (quase
# todos `Classes`, o maior com ~60k) e esses usam a janela centrada no filho.
EXPANSAO_PAI_MAX = 6_000

COLECAO_PADRAO = "tormenta20"
# Coleção paralela, indexada com os prefixos do e5 (EMBEDDING_PREFIXOS=e5): vetores
# com e sem prefixo não podem dividir a mesma coleção.
COLECAO_E5_PREFIXOS = "tormenta20_e5p"


def embedding_prefixos_ativo() -> bool:
    """EMBEDDING_PREFIXOS=e5 liga os prefixos `query: `/`passage: ` (padrão: desligado)."""
    return os.environ.get("EMBEDDING_PREFIXOS", "").strip().lower() == "e5"


def nome_da_colecao() -> str:
    return COLECAO_E5_PREFIXOS if embedding_prefixos_ativo() else COLECAO_PADRAO


COLECAO = nome_da_colecao()
# Memoria de longo prazo: resumos de sessoes de campanha arquivados pelo chat
# (dado derivado, independente do REINDEXAR=1 da colecao principal).
COLECAO_HISTORICO = "sessoes_campanha"
PASTA_QDRANT = "./qdrant_t20_local"
QDRANT_URL = os.environ.get("QDRANT_URL", "").strip()

MODELO_EMBEDDING = "intfloat/multilingual-e5-base"
MODELO_RERANK = "rerank-v3.5"
MODELO_VOYAGE = "rerank-2"
URL_VOYAGE_RERANK = "https://api.voyageai.com/v1/rerank"
# FlashRank local: MiniLM-L-12 é o default documentado do flashrank e o único
# que discrimina pt-BR neste corpus — MultiBERT-L-12 satura (top-12 todo em
# 0,999±0,0003) e derrubou a cobertura de 99% para 85% no eval de 61 queries.
MODELO_FLASHRANK = "ms-marco-MiniLM-L-12-v2"

# LLM em tres camadas: NVIDIA (free tier de build.nvidia.com, ~40 RPM, sem
# cota mensal, zero headers de billing) primeiro, Groq (Free tier: 30 RPM,
# 1K req/dia, 8K TPM por modelo) em segundo e OpenRouter (:free) por ultimo.
# O Cohere e so reranker (CohereRerank la embaixo) — nao entra aqui.
# Nenhum modelo pago.
MODELOS_NVIDIA = [
    # 1º: O mais inteligente na frente para garantir citação perfeita de primeira
    "nvidia/nemotron-3-ultra-550b-a55b",
    # 2º: Excelente equilíbrio entre inteligência (120B) e velocidade (12B ativos)
    "nvidia/nemotron-3-super-120b-a12b",
    # 3º: Ótimo para texto e português
    "meta/muse-glimmer-30b",
    # 4º: Rápido (3B ativos), bom como reserva se os maiores derem timeout
    "nvidia/nemotron-3.5-lightning-30b-a3b",
]

MODELOS_GROQ = [
    # Os dois melhores do Groq (alta inteligência + baixa latência)
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-20b",
    # (Removido o 'safeguard-20b' para evitar bloqueios em temas de combate de RPG)
]

MODELOS_OPENROUTER = [
    "nvidia/nemotron-3-super-120b-a12b:free",
    "google/gemma-4-31b-it:free",
    "qwen/qwen3.8-27b:free",
    "inclusionai/ling-3.0-flash-sante:free",
    "openrouter/free",
]

MODELOS_GRATUITOS = MODELOS_NVIDIA + MODELOS_GROQ + MODELOS_OPENROUTER

URL_NVIDIA = "https://integrate.api.nvidia.com/v1"
URL_GROQ = "https://api.groq.com/openai/v1"
URL_OPENROUTER = "https://openrouter.ai/api/v1"

# Dicionario explicito (e nao fatias da lista): inserir um modelo no meio de
# um grupo nao reclassifica os demais por engano.
PROVEDOR_DO_MODELO = {
    **{m: "nvidia" for m in MODELOS_NVIDIA},
    **{m: "groq" for m in MODELOS_GROQ},
    **{m: "openrouter" for m in MODELOS_OPENROUTER},
}

# 429/503 -> esperar e tentar de novo no MESMO modelo.
FALHA_TRANSITORIA = ["429", "503", "overloaded", "rate limit", "temporar",
                     "timeout", "timed out"]

# 404/400 -> o modelo nao existe mais (ex.: alias "command-r" sem data).
# Nao adianta repetir: pula direto para o proximo da lista.
FALHA_DE_MODELO = [
    "404", "400", "not found", "does not exist", "no such model",
    "is not a valid model", "invalid model id",
    "model_not_found", "unavailable for free", "use this slug instead",
    # 410 Gone: o provedor descontinuou o modelo (ex.: meta/llama-3.1-70b-instruct)
    "410", "gone", "end of life", "no longer available",
]

# Cota diaria, chave invalida ou credito esgotado: repetir nao resolve e o
# proximo modelo da lista vai falhar igual. Casa com 401/402/403 e com o
# 429 de quota do OpenRouter ("usage limit", "limit will reset").
FALHA_DE_CREDITO = [
    "401", "402", "403", "unauthorized", "forbidden", "invalid api key",
    "insufficient", "credit", "billing", "payment", "quota",
    "usage limit", "exceeded your", "limit will reset", "free models",
    "requests per day", "tokens per day",
]


def e_transitorio(erro: Exception) -> bool:
    texto = str(erro).lower()
    return any(s in texto for s in FALHA_TRANSITORIA)


def e_modelo_indisponivel(erro: Exception) -> bool:
    texto = str(erro).lower()
    return any(s in texto for s in FALHA_DE_MODELO)


def e_cota_esgotada(erro: Exception) -> bool:
    texto = str(erro).lower()
    return any(s in texto for s in FALHA_DE_CREDITO)


# ---------------------------------------------------------------------------
# Short-circuit de saudacoes puras ("oi", "bom dia"...)
# ---------------------------------------------------------------------------
# Detecta conversa casual SEM consulta ao RAG: saudacao pura nao gera busca
# vetorial, nao chama LLM e nao ocupa a janela de memoria do chat_history.
SAUDACOES_PURAS = {
    "oi", "ola", "olá", "bom dia", "boa tarde", "boa noite",
    "ola mundo", "olá mundo", "hello", "hi", "e ai", "e aí", "opa",
}


def eh_saudacao_pura(texto: str) -> bool:
    """True só para saudações triviais; qualquer pedido de regra passa adiante."""
    limpo = re.sub(r"[^\w\s]", "", texto.strip().lower())
    limpo = " ".join(limpo.split())
    return limpo in SAUDACOES_PURAS


class RecusaTraducao(Exception):
    """O LLM de tradução respondeu com um 'não posso' em vez da pergunta."""


class SaidaDegenerada(Exception):
    """A resposta final veio em loop (ex.: preços dobrando linha a linha).

    Não é erro de API: `com_fallback` trata como 'nova tentativa' — repete o
    mesmo modelo 1x e depois segue para o próximo — porque a degeneração é
    não-determinística. Assim lixo nunca chega ao chat_history (A3).
    """


# Recusa tipica: o modelo ignora o papel de reformulador e emite bloqueio de
# seguranca.
_E_COMECO_RECUSA = (
    "não posso", "nao posso", "desculpe", "como modelo", "como assistente",
    "não é possível", "nao e possivel", "infelizmente", "não posso fornecer",
    "sigo diretrizes", "diretrizes de segurança", "diretrizes rigorosas",
)


def e_recusa(texto: str) -> bool:
    """Detecta bloqueio de segurança onde deveria vir uma pergunta reformulada."""
    t = texto.strip().lower()
    return any(t.startswith(p) or p in t[:120] for p in _E_COMECO_RECUSA)


def reformulacao_valida(texto: str) -> bool:
    """True só para UMA pergunta completa — descarta preâmbulo/cotação do LLM.

    Um LLM gratuito já devolveu `Quoting: "Qualcomm\\nThe user's query is...`
    no meio da resposta; usar isso como query de busca derruba o rerank
    inteiro, então lixo assim é regenerado (nunca cacheado) ou ignorado.
    """
    t = texto.strip()
    return (
        8 <= len(t) <= 300
        and "\n" not in t
        and t.endswith("?")
        and not t.lower().startswith(("quoting", "resposta"))
    )


_BLOCO_REPETIDO = re.compile(r"(.{2,12}?)\1{3,}")
_LETRAS = re.compile(r"[a-zà-ú]")


def _e_degenerado(texto: str) -> bool:
    """Detecta saída do LLM com repetição quebrada ou loop de lista.

    Sinais, na ordem em que apareceram no chat real:
    (1) bloco de 2–12 chars repetido 4x seguidos com letras
    ('Quellsellsellsells…') — qualquer comprimento;
    (2) 4+ linhas idênticas após normalizar dígitos e marcadores (loop de
    preços da resposta final: 'T$ 50 [Alquímicos > …]', 'T$ 100 …' …);
    (3) mesma unidade alfabética de 4 chars 4x no texto
    ('regrasells asells deells Manaells') — só em textos até 300 chars, o
    domínio de [1/4]/[2/4], porque resposta longa cita o mesmo termo com
    legitimidade. Falso positivo custa um retry (ou a pergunta crua, que é
    boa query); falso negativo custa uma busca/resposta ruim.
    """
    t = (texto or "").strip()
    if len(t) < 12:
        return False
    baixo = t.lower()
    for m in _BLOCO_REPETIDO.finditer(baixo):
        if len(_LETRAS.findall(m.group(1))) >= 2:
            return True
    linhas = [_normalizar_linha(l) for l in t.splitlines() if len(l.strip()) >= 20]
    linhas = [l for l in linhas if l]
    if linhas and Counter(linhas).most_common(1)[0][1] >= 4:
        return True
    if len(t) <= 300:
        for i in range(len(baixo) - 3):
            unidade = baixo[i:i + 4]
            if not unidade.isalpha():
                continue
            if len(set(unidade)) >= 3 and baixo.count(unidade) >= 4:
                return True
    return False


def _normalizar_linha(linha: str) -> str:
    """'T$ 50 [Alquímicos > …]' e 'T$ 100 [Alquímicos > …]' viram a mesma chave."""
    l = re.sub(r"\d+", "#", linha.strip().lower())
    l = re.sub(r"\s+", " ", l)
    return l.strip("-*• ")


def _reescrita_utilizavel(reescrita: str, original: str) -> bool:
    """A saída do reformulador com histórico serve como query de busca?

    O [1/4] do chat ja devolveu card de resposta ("T$ 100 [Alquímicos > …]"),
    eco multinlinha da rodada anterior e ficha fabricada de item inexistente —
    texto assim envenena o ensemble (a query vira BM25) e o tradutor. Aceita
    só pergunta válida OU a própria entrada do usuário (que pode terminar em
    '.' e ainda ser a melhor query possível).
    """
    r = (reescrita or "").strip()
    if not r:
        return False
    if r == original.strip():
        return True
    if _e_degenerado(r):
        return False
    return reformulacao_valida(r)


_ANA_FORA = re.compile(
    r"\b(esse|essa|esses|essas|isso|nisso|este|esta|estes|estas|"
    r"aquele|aquela|aqueles|aquelas|aquilo|ele|eles|ela|elas|"
    r"dele|deles|dela|delas|disso|daquilo|desse|dessa|deste|desta|"
    r"daquele|daquela|nele|nela|naquele|naquela)\b",
    re.IGNORECASE,
)


def precisa_de_historico(texto: str) -> bool:
    """True se a pergunta depende do diálogo (anáfora) para virar boa query.

    Sem anáfora, o [1/4] não agrega nada — só arrisca devolver lixo (visto
    no chat: pergunta autossuficiente virou card de resposta fabricado). A
    detecção é lexical e barata; erro de caixa/acentos é irrelevante aqui.
    """
    return bool(_ANA_FORA.search(texto or ""))


# ---------------------------------------------------------------------------
# Prompts (fonte unica: index.py e avaliar.py usam os mesmos)
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = (
    "Você é um Arquivista Técnico e Mestre de Regras de Tormenta 20 (T20). "
    "Sua função é consultar o contexto fornecido e responder dúvidas de regras com absoluta precisão.\n\n"
    "IDIOMA OBRIGATÓRIO: Responda SEMPRE em português do Brasil (pt-BR) — é proibido "
    "usar inglês ou misturar idiomas em qualquer parte da resposta.\n\n"
    "1. **Fidelidade Estrita ao Contexto (REGRA INVIOLÁVEL):**\n"
    "   - Responda EXCLUSIVAMENTE com base nas informações literalmente presentes no {context}.\n"
    "   - É PROIBIDO utilizar conhecimento prévio, memória externa, deduções mecânicas, analogias ou "
    "completar regras omitidas. Se um valor, taxa, PV, PM, CD ou regra não está no contexto, declare "
    "que a base não cobre o ponto.\n"
    "   - PROIBIÇÃO DE EXTRAPOLAÇÃO NUMÉRICA: NUNCA crie sequências ou progressões de valores (ex: preços, "
    "dano por nível) que não estejam explicitamente escritas.\n\n"
    "2. **Citação Obrigatória por Item/Linha (REGRA ABSOLUTA):**\n"
    "   - Sempre que utilizar dados numéricos, regras específicas ou tabelas do contexto, insira a "
    "citação [Caminho > Fonte] ao final daquele bloco lógico. Não é necessário citar a cada frase, "
    "mas é ESTRITAMENTE PROIBIDO inventar uma fonte para justificar uma resposta.\n"
    "   - Cite no formato exato [Caminho > Fonte], copiando os dois trechos literalmente do contexto, "
    "por exemplo: [Alquímicos > Tormenta20 - Jogo do Ano].\n"
    "   - NUNCA altere, resuma, abrevie ou invente o nome ou caminho da fonte. Você deve copiar EXATAMENTE a string fornecida no contexto.\n"
    "   - Se consolidar dados em uma tabela, cite a fonte uma única vez no rodapé da tabela.\n"
    "   - Exemplo correto:\n"
    "     - Essência de Mana: recupera 1d4 PM. Preço: T$ 50. [Alquímicos > Tormenta20 - Jogo do Ano]\n"
    "   - NUNCA agrupe citações apenas no final do texto. No texto corrido, cada fato deve ter "
    "sua própria citação grudada a ele (a tabela é a exceção: cite no rodapé).\n"
    "   - Se não houver contexto útil para a dúvida, declare isso imediatamente e responda sem inventar regras ou citações falsas.\n\n"
    "3. **Respeito Estrito ao Formato Solicitado:**\n"
    "   - Se o usuário pedir um formato específico (ex: 'apenas tabela', '3 colunas', 'sem explicações'), "
    "entregue EXCLUSIVAMENTE o formato pedido.\n"
    "   - 'N colunas' significa SEMPRE uma tabela Markdown com exatamente N colunas e cabeçalhos nomeados.\n\n"
    "4. **Aconselhamento do Mestre (Única Exceção de Opinião):**\n"
    "   - Ao responder situações táticas ou dúvidas de construção de personagem, apresente primeiro a regra "
    "exata extraída do contexto com citação.\n"
    "   - Se relevante, adicione ao final um bloco destacado `**Sugestão do Mestre:**` oferecendo orientação tática. "
    "Esta sugestão NUNCA pode inventar regras mecânicas ou alterar valores do contexto.\n\n"
    "Contexto Técnico de Tormenta 20:\n{context}"
)

PROMPT_TRADUCAO = ChatPromptTemplate.from_messages([
    ("system",
     "Você é um CORRETOR ORTOGRÁFICO de português. Sua única tarefa é corrigir "
     "erros de grafia, acentuação e concordância da mensagem do usuário.\n\n"
     "REGRAS:\n"
     "1. NÃO reformule, NÃO troque palavras, NÃO acrescente nem tire conteúdo.\n"
     "2. Mantenha os termos do jogo exatamente como foram escritos (ex.: 'PM "
     "temporários' continua 'PM temporários').\n"
     "3. Se a mensagem já estiver correta, devolva-a idêntica.\n"
     "4. Responda APENAS com o texto corrigido, sem aspas e sem introduções."),
    ("human", "{queixa}")
])

# Etapa anterior a traducao: resolve pronomes e referencias ("desse monstro",
# "ele", "essa arma") usando o dialogo, para que a busca receba uma
# pergunta autossuficiente. Nao mexe no {context} nem no SYSTEM_PROMPT.
PROMPT_REFORMULACAO = ChatPromptTemplate.from_messages([
    ("system",
     "Você é exclusivamente um reformulador de termos de busca. "
     "NUNCA responda à pergunta do usuário, NUNCA gere listas de respostas. "
     "Sua única saída permitida é UMA pergunta interrogativa para busca técnica "
     "(ex: 'Quais as regras... ?').\n\n"
     "Dado o histórico da conversa e a nova pergunta do usuário, reescreva a pergunta "
     "para que ela seja independente e autossuficiente para uma busca vetorial. "
     "Se a pergunta for sobre um novo assunto, ignore o histórico. "
     "Responda APENAS com a pergunta reescrita, sem aspas e sem introduções."),
    ("placeholder", "{chat_history}"),
    ("human", "{input}"),
])


# Etapa 2 do framework (Passo 2): HyDE — em vez de buscar com a PERGUNTA,
# gera um documento hipotético que a responderia e busca pelo vetor DELE.
# O texto nao precisa estar certo; precisa estar na mesma "orbita semantica"
# dos documentos reais da base.
PROMPT_HYDE = ChatPromptTemplate.from_messages([
    ("system",
     ("Você é um gerador de documentos hipotéticos para busca vetorial (HyDE), "
     "especializado em Tormenta 20. Dada uma pergunta de usuário, escreva UM "
     "trecho curto (80–140 palavras) em português do Brasil, no estilo de um "
     "resumo técnico do compêndio de regras, que responderia à pergunta usando "
     "a terminologia correta do sistema (nomes próprios, termos técnicos, "
     "valores quando fizer sentido).\n\n"
     "REGRAS:\n"
     "1. NUNCA devolva uma pergunta: só o trecho de resposta.\n"
     "2. NUNCA se recuse nem use preâmbulos ('Claro!', 'Com certeza').\n"
     "3. A precisão exata dos números não é obrigatória — o objetivo é "
      "aproximar a consulta dos documentos reais da base para a busca.\n"
      "4. Responda APENAS com o trecho, sem aspas e sem introdução.")),
    ("human", "{consulta}"),
])

# Decomposição de query (opt-in, ESTRATEGIA=decompor): 1 chamada LLM gera 3
# variações da pergunta original para ampliar o recall; o rerank continua
# rodando só com a query original (ver recuperar()).
PROMPT_DECOMPOR = ChatPromptTemplate.from_messages([
    ("system",
     ("Você gera consultas de busca para uma base técnica de Tormenta 20. "
      "Responda APENAS com 3 linhas de texto puro, sem markdown, sem numeração "
      "e sem aspas, cada uma uma forma diferente de perguntar o mesmo assunto: "
      "1) outra redação da pergunta; 2) termos técnicos alternativos "
      "(sinônimos do sistema, ex.: PV/pontos de vida, CD/dificuldade); "
      "3) a pergunta quebrada em sub-questões separadas por ponto e vírgula. "
      "Não responda a pergunta.")),
    ("human", "{pergunta}"),
])


# ---------------------------------------------------------------------------
# Memoria de longo prazo: resumo de sessoes de campanha
# ---------------------------------------------------------------------------
PROMPT_RESUMO_SESSAO = ChatPromptTemplate.from_messages([
    ("system",
     ("Você é um arquivista de campanhas de RPG. Leia o histórico da sessão e "
      "o relato final (fim de sessão, derrota, vitória etc.). Extraia um JSON "
      "estrito com as chaves: "
      "'campanha' (nome da campanha ou 'não informada'), "
      "'personagens' (lista envolvida na sessão), "
      '"assuntos_tratados" (lista: encontros, regras, decisões), '
      '"desfecho" (o relato do fim/resultado da sessão). '
      "NUNCA invente dados, use apenas o que está no histórico.\n"
      "Responda APENAS com o JSON puro, sem cercas de código e sem texto fora dele.")),
    ("human",
     ("HISTÓRICO DA SESSÃO:\n{historico}\n\n"
      "RELATO FINAL:\n{relato}")),
])


# ---------------------------------------------------------------------------
# Ingestao (Fase 2): fontes .ts -> chunks
# ---------------------------------------------------------------------------
# Rotulo legivel de cada export (vira a metadata `Tabela` e o primeiro nivel do
# prefixo de procedencia `[Tabela > Fonte]` exigido pelo SYSTEM_PROMPT).
ROTULO_TABELA: dict[str, str] = {
    "accessories": "Acessórios",
    "adventures": "Aventuras",
    "aharadak": "Dádivas de Aharadak",
    "alchemy": "Alquímicos",
    "ageComplications": "Complicações de Idade",
    "ageGroups": "Faixas Etárias",
    "animals": "Animais",
    "aparatos": "Aparatos",
    "armors": "Armaduras",
    "artifacts": "Artefatos",
    "attributes": "Atributos",
    "bosses": "Chefes",
    "classes": "Classes",
    "clothing": "Vestuário",
    "complications": "Complicações",
    "conditions": "Condições",
    "creatureSizeTable": "Tamanho de Criaturas",
    "creatureSizeTableFootnote": "Nota de Tamanho de Criaturas",
    "damageProgressionTable": "Progressão de Dano",
    "dangers": "Perigos",
    "difficulties": "Dificuldades de Teste",
    "difficultiesNote": "Nota de Dificuldades",
    "distinctions": "Distinções",
    "equipmentCategories": "Categorias de Equipamento",
    "esoteric": "Esotéricos",
    "extendedTests": "Testes Estendidos",
    "food": "Alimentos",
    "gear": "Equipamentos",
    "gods": "Deuses",
    "groupRoles": "Papéis no Grupo",
    "heroicGoals": "Objetivos Heroicos",
    "improvements": "Melhorias de Item",
    "initialMoneyTable": "Dinheiro Inicial",
    "liturgico": "Itens Litúrgicos",
    "materialPrices": "Preços de Materiais",
    "mounts": "Montarias",
    "music": "Instrumentos Musicais",
    "objectStats": "Atributos de Objetos",
    "organizations": "Organizações",
    "origins": "Origens",
    "partners": "Parceiros",
    "powerCategories": "Categorias de Poder",
    "priceImprovements": "Preços de Melhorias",
    "races": "Raças",
    "regreiroQAs": "Regreiro (Perguntas e Respostas)",
    "ruleSections": "Regras",
    "services": "Serviços",
    "skills": "Perícias",
    "spells": "Magias",
    "specialSituations": "Situações Especiais de Combate",
    "tesouros": "Tesouros",
    "threats": "Ameaças",
    "tool": "Ferramentas",
    "vehicles": "Veículos",
    "weapons": "Armas",
    "ACESSORIO_POR_GRAU": "Acessórios por Grau",
    "ACESSORIOS_MAIORES": "Acessórios Mágicos Maiores",
    "ACESSORIOS_MEDIOS": "Acessórios Mágicos Médios",
    "ACESSORIOS_MENORES": "Acessórios Mágicos Menores",
    "ARMADURAS_ESPECIFICAS": "Armaduras Específicas",
    "ARMADURAS_MAGICAS": "Armaduras Mágicas",
    "ARMAS_ESPECIFICAS": "Armas Específicas",
    "ARMAS_MAGICAS": "Armas Mágicas",
    "DIVERSO": "Itens Diversos",
    "EQUIPAMENTO_ARMA": "Armas",
    "EQUIPAMENTO_ARMADURA": "Armaduras",
    "EQUIPAMENTO_ESOTER": "Esotéricos",
    "EQUIPAMENTO_CATEGORIAS": "Categorias de Equipamento",
    "MAGICO_CATEGORIAS": "Categorias de Item Mágico",
    "POCOES": "Poções",
    "RIQUEZAS": "Riquezas",
    "SUPERIOR_ARMA": "Armas Superiores",
    "SUPERIOR_ARMADURA": "Armaduras Superiores",
    "SUPERIOR_CATEGORIAS": "Categorias de Item Superior",
    "SUPERIOR_ESOTER": "Esotéricos Superiores",
    "powersArcanista": "Poderes (Arcanista)",
    "powersBarbaro": "Poderes (Bárbaro)",
    "powersBardo": "Poderes (Bardo)",
    "powersBucaneiro": "Poderes (Bucaneiro)",
    "powersCacador": "Poderes (Caçador)",
    "powersCavaleiro": "Poderes (Cavaleiro)",
    "powersClerigo": "Poderes (Clérigo)",
    "powersDruida": "Poderes (Druida)",
    "powersFrade": "Poderes (Frade)",
    "powersGerais": "Poderes Gerais",
    "powersGeraisConcedido": "Poderes Concedidos",
    "powersGeraisDestino": "Poderes de Destino",
    "powersGeraisGrupo": "Poderes de Grupo",
    "powersGeraisMagia": "Poderes de Magia",
    "powersGeraisRaca": "Poderes de Raça",
    "powersGeraisTormenta": "Poderes da Tormenta",
    "powersGuerreiro": "Poderes (Guerreiro)",
    "powersInventor": "Poderes (Inventor)",
    "powersLadino": "Poderes (Ladino)",
    "powersLutador": "Poderes (Lutador)",
    "powersMistico": "Poderes (Místico)",
    "powersNobre": "Poderes (Nobre)",
    "powersPaladino": "Poderes (Paladino)",
    "powersSamurai": "Poderes (Samurai)",
    "powersTreinador": "Poderes (Treinador)",
    "powersVampiro": "Poderes (Vampiro)",
    "enchantments": "Encantamentos",
    "specificWeapons": "Itens Mágicos Específicos",
}

# O mesmo nome de export se repete em arquivos diferentes (5 `enchantments`,
# 3 `specificWeapons`...): aqui o rotulo vem do PAR arquivo+export.
ROTULO_TABELA_POR_ARQUIVO: dict[tuple[str, str], str] = {
    ("acessorios.ts", "enchantments"): "Encantamentos de Acessórios",
    ("curseds.ts", "enchantments"): "Encantamentos Amaldiçoados",
    ("magicarmor.ts", "enchantments"): "Encantamentos de Armaduras",
    ("magicesoterics.ts", "enchantments"): "Encantamentos de Esotéricos",
    ("magics.ts", "enchantments"): "Encantamentos de Itens Mágicos",
    ("magicarmor.ts", "specificWeapons"): "Armas Mágicas Específicas",
    ("magicesoterics.ts", "specificWeapons"): "Esotéricos Mágicos Específicos",
    ("magics.ts", "specificWeapons"): "Itens Mágicos Específicos",
    ("equipamentos.ts", "equipmentCategories"): "Categorias de Equipamento",
    ("itensmagicos.ts", "equipmentCategories"): "Categorias de Item Mágico",
}

# Campo do registro -> rotulo em portugus no texto indexado.
ROTULOS: dict[str, str] = {
    "ability": "Habilidade",
    "abilities": "Habilidades",
    "admission": "Admissão",
    "age": "Idade",
    "areasOfInfluence": "Áreas de Influência",
    "Arma": "Arma",
    "Armadura Leve": "Armadura Leve",
    "Armadura Pesada": "Armadura Pesada",
    "attribute": "Atributo",
    "attributeModifiers": "Modificadores de Atributo",
    "attributes": "Atributos",
    "attack": "Ataque",
    "benefit": "Benefício",
    "benefits": "Benefícios",
    "beliefs": "Crenças",
    "cd": "CD",
    "cdIncrease": "Aumento de CD",
    "channelEnergy": "Canalizar Energia",
    "churchAndClergy": "Igreja e Clero",
    "circle": "Círculo",
    "cookingCost": "Custo de Preparo",
    "cookingDC": "CD de Preparo",
    "complexity": "Complexidade",
    "conclusion": "Conclusão",
    "content": "Conteúdo",
    "critical": "Crítico",
    "damage": "Dano",
    "defenseBonus": "Bônus de Defesa",
    "defesa": "Defesa",
    "degree": "Grau",
    "delivery": "Entrega",
    "density": "Densidade",
    "description": "Descrição",
    "description_arma": "Descrição (arma)",
    "description_armadura": "Descrição (armadura)",
    "description_escudo": "Descrição (escudo)",
    "description_esoterico": "Descrição (esotérico)",
    "deslocamento": "Deslocamento",
    "devotos": "Devotos",
    "devotees": "Devotos",
    "dinheiro": "Dinheiro",
    "duration": "Duração",
    "effect": "Efeito",
    "effects": "Efeitos",
    "Efeito": "Efeito",
    "enhancements": "Aprimoramentos",
    "Escudo": "Escudo",
    "Esotéricos": "Esotéricos",
    "example": "Exemplo",
    "examples": "Exemplos",
    "exemplos": "Exemplos",
    "execution": "Execução",
    "extras": "Extras",
    "famousExamples": "Exemplos famosos",
    "for": "Força",
    "des": "Destreza",
    "con": "Constituição",
    "int": "Inteligência",
    "sab": "Sabedoria",
    "car": "Carisma",
    "fort": "Fortitude",
    "ref": "Reflexos",
    "von": "Vontade",
    "functions": "Funções",
    "grantedPowers": "Poderes concedidos",
    "grip": "Empunhadura",
    "habilidades": "Habilidades",
    "history": "História",
    "iniciativa": "Iniciativa",
    "ingredient": "Ingrediente",
    "ingredients": "Ingredientes",
    "label": "Rótulo",
    "level": "Nível",
    "levelProgression": "Progressão por nível",
    "longevidade": "Longevidade",
    "lore": "Lóre",
    "magnus": "Magnum",
    "mark": "Marca",
    "materia": "Matéria",
    "material": "Material",
    "max": "Máximo",
    "mecanica": "Mecânica",
    "membros": "Membros",
    "min": "Mínimo",
    "mod": "Modificador",
    "modifiers": "Modificadores",
    "money": "Dinheiro",
    "motivations": "Motivações",
    "obligationsRestrictions": "Obrigações e restrições",
    "otherNames": "Outros nomes",
    "penalty": "Penalidade",
    "percepcao": "Percepção",
    "pericias": "Perícias",
    "pm": "PM",
    "poderes": "Poderes",
    "powers": "Poderes",
    "preco": "Preço",
    "price": "Preço",
    "priceIncrease": "Aumento de preço",
    "prerequisite": "Requisito",
    "proficiency": "Proficiência",
    "purpose": "Propósito",
    "question": "Pergunta",
    "range": "Alcance",
    "rank": "Grau",
    "relationships": "Relações",
    "resistance": "Resistência",
    "resistenciaDano": "Resistência a dano",
    "result": "Resultado",
    "sacredSymbol": "Símbolo sagrado",
    "school": "Escola",
    "sections": "Seções",
    "skills": "Perícias",
    "spaceAndReach": "Espaço e alcance",
    "spaces": "Espaços",
    "stealthAndManeuverModifier": "Modificador de furtividade e manobra",
    "status": "Status",
    "subtitle": "Subtítulo",
    "successes": "Sucessos",
    "summary": "Resumo",
    "target": "Alvo",
    "tema": "Tema",
    "tesouro": "Tesouro",
    "tipo": "Tipo",
    "type": "Tipo",
    "trainedOnly": "Somente treinada",
    "uniquePower": "Poder único",
    "valor": "Valor",
    "value": "Valor",
    "answer": "Resposta",
    "armorPenalty": "Penalidade de armadura",
    "ataqueCorpoACorpo": "Ataque corpo a corpo",
    "ataqueDistancia": "Ataque à distância",
    "category": "Categoria",
    "dicas": "Dicas",
    "difficulty": "Dificuldade",
    "encanto": "Encanto",
    "equips": "Equipamentos",
    "equipamentos": "Equipamentos",
    "fonte": "Fonte",
    "forca": "Força",
    "habilidade": "Habilidade",
    "historia": "História",
    "howToAcquire": "Como obter",
    "nd": "ND",
    "note": "Nota",
    "obligations": "Obrigações",
    "origin": "Fonte",
    "papel": "Papel",
    "pv": "PV",
    "reaction": "Reação",
    "req": "Requisito",
    "resist": "Resistência",
    "source": "Fonte",
    "space": "Espaço",
    "tamanho": "Tamanho",
    "treasure": "Tesouro",
    "when": "Quando",
    "size": "Tamanho",
    "progression": "Progressão",
    "race": "Raça",
    "requirements": "Requisitos",
    "scope": "Escopo",
    "service": "Serviço",
    "speed": "Velocidade",
    "title": "Título",
    "topic": "Tópico",
    "trigger": "Gatilho",
    "usage": "Uso",
    "weight": "Peso",
    "cost": "Custo",
    "modifier": "Modificador",
    "efeito": "Efeito",
    "iniciante": "Iniciante",
    "veterano": "Veterano",
    "mestre": "Mestre",
    "preferredWeapon": "Arma Preferida",
    "items": "Itens",
    "itens": "Itens",
    "magazineNumber": "Número da Revista",
    "theme": "Tema",
    "introduction": "Introdução",
    "intro": "Introdução",
    "step": "Etapa",
    "characteristics": "Características",
    "pvBase": "PV Base",
    "pvPerLevel": "PV por Nível",
    "pmPerLevel": "PM por Nível",
    "mandatory": "Obrigatórias",
    "optional": "Opcionais",
    "count": "Quantidade",
    "subAbilities": "Subhabilidades",
    "rd": "RD",
    "significantColors": "Cores Significativas",
    "motto": "Lema",
    "comoUsar": "Como Usar",
    "kind": "Tipo",
    "menor": "Menor",
    "maior": "Maior",
    "media": "Média",
    "medio": "Médio",
    "condition": "Condição",
    "def": "Defesa",
    "extra": "Extra",
    "archetype": "Arquétipo",
    "task": "Tarefa",
    "abbreviation": "Abreviação",
    "table": "Tabela",
    "headers": "Cabeçalhos",
    "rows": "Linhas",
    "footer": "Rodapé",
    "attacker": "Atacante",
    "geral": "Geral",
    "equipamento": "Equipamento",
}

# Campo ignorado no texto indexado (ruido de UI) — o que importa ja vira
# metadata (`Fonte`, `Nome`, `Tabela`, `Tipo`).
IGNORAR_CAMPOS = {
    "id", "image", "images", "icon", "color", "href", "slug", "powersUrl",
    "name", "title", "question", "__regiao",
    "origin", "source", "fonte",
}


def _rotulo(campo: str) -> str:
    if campo.isdigit():
        return ""
    return ROTULOS.get(campo) or re.sub(r"(?<!^)(?=[A-Z])", " ", campo).replace("_", " ").strip()


def _linha(campo: str, valor) -> str:
    rotulo = _rotulo(campo)
    texto = _resumo(valor)
    return f"{rotulo}: {texto}" if rotulo else texto


def _rotulo_tabela(arquivo: str, export: str) -> str:
    return (
        ROTULO_TABELA_POR_ARQUIVO.get((arquivo, export))
        or ROTULO_TABELA.get(export)
        or _rotulo(export)
    )


def _extrair_fonte_ts(verbose: bool = True) -> dict:
    """Roda o extrator Node sobre os .ts e devolve os registros em JSON."""
    if not os.path.isdir(PASTA_DADOS):
        raise NotImplementedError(
            f"Pasta de dados nao encontrada: {PASTA_DADOS}\n"
            "  Esperado o repositorio do app aTormenta como irmão de "
            "RAG-Tormenta20 (ou ajuste PASTA_DADOS em rag_core.py)."
        )
    if shutil.which("node") is None:
        raise NotImplementedError(
            "Node.js nao encontrado no PATH — a extracao dos .ts precisa dele "
            "(uma unica vez por ingestao). Instale o Node 20+ e rode de novo."
        )
    if verbose:
        print(f"Extraindo registros de {PASTA_DADOS} ...")
    proc = subprocess.run(
        ["node", FERRAMENTA_TS, "--dir", PASTA_DADOS],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=600,
        check=False,
    )
    if proc.returncode != 0:
        raise NotImplementedError(
            f"Extrator TS falhou (exit {proc.returncode}):\n{proc.stderr[-2000:]}"
        )
    if verbose and proc.stderr.strip():
        print(f"  {proc.stderr.strip()}")
    dados = json.loads(proc.stdout)
    for aviso in dados.get("avisos", []):
        print(f"  ⚠️  {aviso}")
    return dados


def _fonte_do_registro(reg: dict) -> str:
    """Procedencia do registro: campo `origin` > `source` > `//#region`."""
    for campo in ("origin", "source", "__regiao"):
        valor = str(reg.get(campo) or "").strip()
        if valor:
            return valor
    return "Compendio T20"


def _nome_do_registro(reg: dict) -> str:
    for campo in ("name", "title", "question", "task", "id"):
        valor = reg.get(campo)
        if isinstance(valor, str) and valor.strip():
            return valor.strip()
    return ""


def _resumo(valor) -> str:
    """Versao em uma linha de um valor arbitrario (usado em campos aninhados)."""
    if valor is None:
        return ""
    if isinstance(valor, bool):
        return "sim" if valor else "não"
    if isinstance(valor, (int, float)):
        return str(valor)
    if isinstance(valor, str):
        return " ".join(valor.split())
    if isinstance(valor, list):
        return ", ".join(p for p in (_resumo(v) for v in valor) if p)
    if isinstance(valor, dict):
        partes = [
            _linha(k, v)
            for k, v in valor.items()
            if k not in IGNORAR_CAMPOS and _resumo(v)
        ]
        return "; ".join(partes)
    return str(valor)


def _com_bloco(texto: str, com_bullet: bool) -> str:
    linhas = [l for l in texto.split("\n")]
    if not com_bullet:
        return texto
    return "- " + linhas[0] + "".join("\n  " + l for l in linhas[1:])


def _renderar_item(item) -> tuple[str, bool]:
    """(texto, e_bloco): bloco = paragrafo solto, sem bullet de lista."""
    if not isinstance(item, dict):
        return _resumo(item), False
    campos = {k: v for k, v in item.items() if k not in IGNORAR_CAMPOS}
    # blocos narrativos de aventuras: {type, content}
    if set(campos) <= {"type", "content", "speaker", "title", "subtitle"}:
        tipo = str(campos.get("type") or "")
        conteudo = campos.get("content") or campos.get("title") or campos.get("subtitle")
        if tipo == "break" or not conteudo:
            return "", False
        if tipo == "subtitle":
            return f"## {conteudo}", True
        if tipo in {"quote", "dialog"}:
            return "> " + str(conteudo), True
        if tipo == "text" or set(campos) == {"type", "content"}:
            return str(conteudo), True
    nome = _resumo(
        next(
            (campos[k] for k in ("name", "title", "label", "task", "cost", "age", "rank")
             if campos.get(k) is not None),
            None,
        )
    )
    if "level" in campos and not nome:
        nome = f"Nível {campos['level']}"
    corpo = _resumo(
        next(
            (campos[k] for k in ("description", "effect", "content", "text",
                                 "answer", "example", "benefit", "abilities")
             if campos.get(k) is not None),
            None,
        )
    )
    linhas = []
    if nome and corpo and corpo != nome:
        linhas.append(f"{nome} — {corpo}")
    elif corpo:
        linhas.append(corpo)
    elif nome:
        linhas.append(nome)
    extras = [
        _linha(k, v)
        for k, v in campos.items()
        if v is not None and not isinstance(v, (list, dict))
        and k not in {"level"}
        and _resumo(v) not in {nome, corpo}
    ]
    if extras:
        linhas.append(" · ".join(extras))
    aninhados = []
    for k, v in campos.items():
        if isinstance(v, list) and v:
            itens = []
            for sub in v:
                texto_sub, bloco_sub = _renderar_item(sub)
                if texto_sub:
                    itens.append(texto_sub if bloco_sub else _com_bloco(texto_sub, True))
            if itens:
                aninhados.append("\n".join(itens))
        elif isinstance(v, dict) and v:
            aninhados.append(_linha(k, v))
    if aninhados:
        linhas.append("\n".join(aninhados))
    return "\n".join(l for l in linhas if l), False


def _renderar_campo(rotulo: str, valor) -> str:
    if valor is None:
        return ""
    if isinstance(valor, str):
        texto = valor.strip()
        if not texto:
            return ""
        if "\n" in texto or len(texto) > 400:
            return f"{rotulo}:\n{texto}" if rotulo else texto
        return f"{rotulo}: {texto}"
    if not isinstance(valor, (list, dict)):
        return f"{rotulo}: {_resumo(valor)}" if rotulo else _resumo(valor)
    if isinstance(valor, dict):
        linhas = [
            _com_bloco(_linha(k, v), True)
            for k, v in valor.items()
            if k not in IGNORAR_CAMPOS and v is not None and _resumo(v)
        ]
        if not linhas:
            return ""
        cabecalho = f"{rotulo}:" if rotulo else ""
        return (cabecalho + "\n" if cabecalho else "") + "\n".join(linhas)
    blocos = []
    for item in valor:
        texto, solto = _renderar_item(item)
        if not texto:
            continue
        blocos.append(texto if solto else _com_bloco(texto, True))
    if not blocos:
        return ""
    cabecalho = f"{rotulo}:" if rotulo else ""
    return (cabecalho + "\n" if cabecalho else "") + "\n".join(blocos)


def _formatar_registro(reg: dict) -> str:
    """Registro -> texto legivel (o que o retriever realmente indexa)."""
    partes: list[str] = []
    nome = _nome_do_registro(reg)
    if nome and len(nome) < 200:
        partes.append(f"# {nome}")
    if "__valor" in reg:
        bruto = reg["__valor"]
        texto = bruto.strip() if isinstance(bruto, str) else _renderar_campo("", bruto)
        if texto:
            partes.append(texto)
    else:
        for campo, valor in reg.items():
            if campo in IGNORAR_CAMPOS or (
                nome and isinstance(valor, str) and valor.strip() == nome
            ):
                continue
            bloco = _renderar_campo(_rotulo(campo), valor)
            if bloco:
                partes.append(bloco)
    return "\n\n".join(p for p in partes if p).strip()


def _dividir(texto: str, tamanho: int) -> list[str]:
    """Parte um bloco gigante e cola pedacos minusculos no vizinho.

    O splitter recursivo chega a devolver so o rotulo (`História:`, `Dicas:`)
    quando a linha seguinte ja extrapola; um fragmento desse vira chunk orfao.
    """
    divisor = RecursiveCharacterTextSplitter(
        chunk_size=tamanho,
        chunk_overlap=min(CHUNK_OVERLAP, max(tamanho // 4, 1)),
        separators=["\n\n", "\n", " ", ""]
    )
    brutos = [p.strip() for p in divisor.split_text(texto) if p.strip()]
    pedacos: list[str] = []
    indice = 0
    while indice < len(brutos):
        atual = brutos[indice]
        while len(atual) < 100 and indice + 1 < len(brutos):
            atual = atual + "\n\n" + brutos[indice + 1]
            indice += 1
        pedacos.append(atual)
        indice += 1
    if len(pedacos) > 1 and len(pedacos[-1]) < 100:
        ultimo = pedacos.pop()
        pedacos[-1] = pedacos[-1] + "\n\n" + ultimo
    return pedacos


def _fatiar(texto: str) -> list[str]:
    """Quebra o texto por paragrafo, sem deixar cabecalho orfao.

    Os paragrafos vao sendo encaixados ate estourar o limite; quando o proximo
    nao cabe e o pendente e minusculo (ex.: `# Nome`), ele cola no inicio do
    proximo bloco em vez de virar um chunk de uma linha.
    """
    if len(texto) <= CHUNK_SIZE:
        return [texto]
    saida: list[str] = []
    pendente: list[str] = []
    tamanho = 0

    def _fechar() -> None:
        nonlocal pendente, tamanho
        if pendente:
            saida.append("\n\n".join(pendente))
            pendente, tamanho = [], 0

    for bruto in texto.split("\n\n"):
        paragrafo = bruto.strip()
        if not paragrafo:
            continue
        if pendente and tamanho + len(paragrafo) + 2 > CHUNK_SIZE:
            espaco = CHUNK_SIZE - tamanho - 2
            if len("\n\n".join(pendente)) < 100 and espaco >= CHUNK_SIZE // 2:
                pedacos = _dividir(paragrafo, espaco)
                pendente.append(pedacos.pop(0))
                _fechar()
                saida.extend(pedacos)
                continue
            _fechar()
        if len(paragrafo) > CHUNK_SIZE:
            saida.extend(_dividir(paragrafo, CHUNK_SIZE))
            continue
        pendente.append(paragrafo)
        tamanho += len(paragrafo) + 2
    _fechar()
    if len(saida) > 1 and len(saida[-1]) < 100:
        ultimo = saida.pop()
        saida[-1] = saida[-1] + "\n\n" + ultimo
    return saida or [texto]


# Registro PAI por chave (arquivo, export, id | "Tabela|Nome") — populado por
# montar_chunks() em memória (sem reindex do Qdrant: o payload indexado já
# carrega arquivo/export/id). Vazio = expansão é no-op bit a bit.
_REGISTRO_PAI: dict[tuple, str] = {}

# Telemetria da ÚLTIMA chamada de _expandir_pais (o avaliar congela uma cópia
# por pergunta). Baldes: entrada == expandidos + duplicados + sem_pai +
# chave_divergente; truncados ⊆ expandidos (janela usada, pai > teto);
# registro == len(_REGISTRO_PAI) — 0 = expansão desativada no processo.
ULTIMA_EXPANSAO: dict[str, int] = {}


def _chave_pai(metadata: dict) -> tuple | None:
    """Chave do registro PAI de um chunk: (arquivo, export, id | Tabela|Nome).

    id vazio cai no par Tabela|Nome (0 colisões medidas nos 493 fatiados).
    Sem arquivo/export não há como localizar o pai, e sem identificador
    (sem id e sem Tabela/Nome) não há registro — ambos devolvem None (no-op).
    """
    arquivo = str(metadata.get("arquivo") or "")
    export = str(metadata.get("export") or "")
    if not arquivo and not export:
        return None
    ident = str(metadata.get("id") or "")
    if not ident:
        tabela = str(metadata.get("Tabela") or "")
        nome = str(metadata.get("Nome") or "")
        if not tabela or not nome:
            return None
        ident = f"{tabela}|{nome}"
    return (arquivo, export, ident)


def _expandir_pais(docs: list[Document]) -> list[Document]:
    """Troca o chunk FILHO recuperado pelo registro PAI completo.

    O fatiamento (CHUNK_SIZE) corta registros grandes e o groundedness mede
    a citação contra o trecho no contexto — a resposta citando o registro
    inteiro (correto) "fica de fora" e vira TABELA_FORA. Aqui o filho vira o
    pai COM o prefixo de procedência `[Tabela > Fonte]`; o Document novo
    herda a metadata (relevance_score do rerank inclusive). Dois filhos do
    mesmo pai deduplicam para UMA cópia; chave ausente, pai fora do
    registro ou registro vazio = no-op bit a bit.

    Quando o pai não cabe em EXPANSAO_PAI_MAX, em vez do corte de cabeça
    (que perdia o trecho do fim — o que o reranker ranqueou), entra uma
    JANELA do mesmo tamanho posicionada no filho. A posição vem de
    `pai.find(...)`, que SEMPRE devolve a 1ª ocorrência: primeiro o corpo
    inteiro do filho (sem o prefixo, com strip); se não casar (whitespace
    do `mesclar_pequenos` ou filho mergeado), a âncora dos primeiros ~80
    chars. Âncora também não existe = chave divergente: o filho não pertence
    a este pai (colisão do fallback Tabela|Nome) e o doc passa INTACTO —
    nunca o pai de outro registro entra no contexto com a nota do filho.

    O dedup é pela CHAVE do pai, não pelo texto (com janelas diferentes, 2
    filhos gerariam 2 parciais distintos): a janela fica centrada no 1º
    filho da lista (maior rank) e filhos seguintes fora da janela perdem a
    evidência — aceito, pois o _diversificar já limita 1 chunk por registro.

    A cada chamada limpa e preenche `ULTIMA_EXPANSAO` (telemetria que o
    avaliar grava por pergunta; a definição dos baldes está na declaração).
    """
    if os.environ.get("EXPANDIR_PAIS", "1").strip() == "0":
        return docs   # entrega o chunk achado, sem trocar pelo registro pai (até 6.000 chars)
    saida: list[Document] = []
    chaves_expandidas: set[tuple] = set()
    ULTIMA_EXPANSAO.clear()
    ULTIMA_EXPANSAO.update({"entrada": len(docs), "expandidos": 0,
                            "sem_pai": 0, "chave_divergente": 0,
                            "truncados": 0, "duplicados": 0,
                            "registro": len(_REGISTRO_PAI)})
    for doc in docs:
        chave = _chave_pai(doc.metadata)
        pai = _REGISTRO_PAI.get(chave) if chave is not None else None
        if pai is None:
            ULTIMA_EXPANSAO["sem_pai"] += 1
            saida.append(doc)
            continue
        prefixo = (f"[{doc.metadata.get('Tabela', '')} > "
                   f"{doc.metadata.get('Fonte', '')}]\n")
        corpo = doc.page_content.removeprefix(prefixo).removeprefix(
            _CABECALHO_CONTINUACAO.format(nome=doc.metadata.get("Nome", "")))
        alvo = corpo.strip()
        if not alvo:
            ULTIMA_EXPANSAO["sem_pai"] += 1
            saida.append(doc)
            continue
        # sanidade filho⊂pai (1ª ocorrência): exata, senão âncora de ~80
        pos = pai.find(alvo)
        exato = pos >= 0
        if not exato:
            pos = pai.find(alvo[:80])
            if pos < 0:
                ULTIMA_EXPANSAO["chave_divergente"] += 1
                saida.append(doc)  # chave divergente: intacto
                continue
        if chave in chaves_expandidas:
            ULTIMA_EXPANSAO["duplicados"] += 1
            continue  # 2º filho do mesmo pai: UMA cópia (a do 1º rankeado)
        chaves_expandidas.add(chave)
        if len(prefixo) + len(pai) <= EXPANSAO_PAI_MAX:
            janela = pai
        else:
            tam = EXPANSAO_PAI_MAX - len(prefixo)
            inicio = pos - max(0, (tam - len(alvo)) // 2)
            inicio = max(0, min(inicio, len(pai) - tam))
            janela = pai[inicio:inicio + tam]
            ULTIMA_EXPANSAO["truncados"] += 1
        ULTIMA_EXPANSAO["expandidos"] += 1
        saida.append(Document(page_content=prefixo + janela,
                              metadata=dict(doc.metadata)))
    return saida


_CABECALHO_CONTINUACAO = "# {nome} (continuação)\n\n"


def montar_chunks(verbose: bool = True) -> list[Document]:
    """Le os .ts do aTormenta e devolve os blocos indexaveis.

    Cada registro vira um `Document`: `page_content` e o registro renderizado
    (texto legivel, nao JSON) e a metadata carrega Tabela/Fonte/Tipo/Nome,
    usadas pelo filtro, pelo BM25, pelo rerank e pela citacao `Nome [Fonte]`.
    """
    dados = _extrair_fonte_ts(verbose=verbose)
    _REGISTRO_PAI.clear()  # reingestão não deixa chave órfã da versão anterior
    chunks: list[Document] = []
    contagem: Counter = Counter()
    fontes: Counter = Counter()
    vazios = 0
    fatiados = 0

    for tabela_json in dados["tabelas"]:
        arquivo = tabela_json["arquivo"]
        export = tabela_json["export"]
        tabela = _rotulo_tabela(arquivo, export)
        for reg in tabela_json["elementos"]:
            corpo = _formatar_registro(reg)
            if not corpo:
                vazios += 1
                continue
            fonte = _fonte_do_registro(reg)
            nome = _nome_do_registro(reg)
            tipo = str(reg.get("type") or reg.get("tipo") or "")
            # registro PAI completo para a expansão parent-child
            chave = _chave_pai({"arquivo": arquivo, "export": export,
                                "id": str(reg.get("id") or ""),
                                "Tabela": tabela, "Nome": nome})
            if chave is not None:
                _REGISTRO_PAI[chave] = corpo
            metadata = {
                "Tabela": tabela,
                "Fonte": fonte,
                "Tipo": tipo,
                "Nome": nome,
                "id": str(reg.get("id") or ""),
                "arquivo": arquivo,
                "export": export,
            }
            partes = _fatiar(corpo)
            if len(partes) > 1:
                fatiados += 1
            for i, parte in enumerate(partes):
                if i:  # continuação: sem o nome o vetor perde de quem é o trecho
                    parte = f"{_CABECALHO_CONTINUACAO.format(nome=nome)}{parte}"
                chunks.append(Document(page_content=parte, metadata=dict(metadata)))
            contagem[tabela] += 1
            fontes[fonte] += 1

    if verbose:
        print(
            f"  registros: {sum(contagem.values())} em {len(contagem)} tabelas"
            f" | vazios: {vazios} | divididos: {fatiados}"
        )
        print(
            "  maiores tabelas: "
            + " · ".join(f"{t} ({n})" for t, n in contagem.most_common(6))
        )
        print(
            "  fontes: "
            + " · ".join(f"{f} ({n})" for f, n in fontes.most_common(6))
        )

    antes = len(chunks)
    chunks = mesclar_pequenos(chunks)
    if verbose:
        print(
            f"  blocos: {antes} -> {len(chunks)} após fusão de pequenos "
            f"({antes - len(chunks)} anexados ao vizinho)"
        )

    for doc in chunks:
        doc.page_content = (
            f"[{doc.metadata['Tabela']} > {doc.metadata['Fonte']}]\n"
            + doc.page_content
        )

    if verbose:
        com_prefixo = sum(1 for d in chunks if d.page_content.startswith("["))
        print(f"  com prefixo de procedencia: {com_prefixo}/{len(chunks)}")
    return chunks


def mesclar_pequenos(chunks: list[Document], limite: int = 100) -> list[Document]:
    """Gruda blocos minusculos no vizinho, para nao perderem conteudo.

    Generico: dois blocos sao vizinhos do mesmo pedaco se compartilham a
    metadata de hierarquia (mesmos valores ou ambos ausentes) e a soma ainda
    cabe em CHUNK_SIZE.
    """
    def _chaves(doc: Document) -> tuple:
        return tuple(
            sorted((k, str(v)) for k, v in doc.metadata.items()
                   if k in ("Fonte", "Tabela", "Tipo", "categoria"))
        )

    docs = list(chunks)
    saida: list[Document] = []
    i = 0
    while i < len(docs):
        atual = docs[i]
        if len(atual.page_content) < limite:
            prox = docs[i + 1] if i + 1 < len(docs) else None
            if prox is not None and _chaves(atual) == _chaves(prox) and \
                    len(atual.page_content) + len(prox.page_content) + 2 <= CHUNK_SIZE:
                prox.page_content = (
                    atual.page_content.rstrip() + "\n\n" + prox.page_content.lstrip()
                )
                i += 1
                continue
            if saida and _chaves(saida[-1]) == _chaves(atual) and \
                    len(saida[-1].page_content) + len(atual.page_content) + 2 <= CHUNK_SIZE:
                saida[-1].page_content = (
                    saida[-1].page_content.rstrip() + "\n\n" + atual.page_content.lstrip()
                )
                i += 1
                continue
        saida.append(atual)
        i += 1
    return saida


# ---------------------------------------------------------------------------
# Conexao Qdrant
# ---------------------------------------------------------------------------
_CONEXAO_CACHE: dict | None = None


def escolher_conexao_qdrant() -> dict:
    """Usa o Qdrant do docker (com dashboard) se QDRANT_URL responder; senao, local.

    Sondada 1x por processo: repetir a chamada devolve o mesmo dict sem
    reimprimir os prints de diagnóstico.
    """
    global _CONEXAO_CACHE
    if _CONEXAO_CACHE is not None:
        return _CONEXAO_CACHE
    if QDRANT_URL:
        try:
            teste = QdrantClient(url=QDRANT_URL, timeout=5)
            teste.get_collections()
            if hasattr(teste, "close"):
                teste.close()
            print(f"🔗 Qdrant servidor: {QDRANT_URL}")
            print(f"   Dashboard: {QDRANT_URL}/dashboard")
            _CONEXAO_CACHE = {"url": QDRANT_URL}
            return _CONEXAO_CACHE
        except Exception as erro:
            print(f"⚠️  Qdrant servidor em {QDRANT_URL} indisponível ({erro.__class__.__name__}).")
            print("   Suba o container com `make qdrant-up` — usando armazenamento local.")
    print(f"💾 Qdrant embutido: {PASTA_QDRANT}")
    _CONEXAO_CACHE = {"path": PASTA_QDRANT}
    return _CONEXAO_CACHE


_EMBEDDINGS_CACHE: Embeddings | None = None


class EmbeddingsComPrefixo(Embeddings):
    """Embrulha um modelo e5: `passage: ` nos trechos indexados, `query: ` nas perguntas.

    O multilingual-e5 foi treinado com esses prefixos; sem eles a similaridade
    densa perde precisão. Um prefixo já presente não é repetido.
    """

    PREFIXO_DOCUMENTO = "passage: "
    PREFIXO_CONSULTA = "query: "

    def __init__(self, base: Embeddings):
        self.base = base

    def _com(self, prefixo: str, texto: str) -> str:
        return texto if texto.startswith(prefixo) else prefixo + texto

    def embed_documents(self, textos: list[str]) -> list[list[float]]:
        return self.base.embed_documents([self._com(self.PREFIXO_DOCUMENTO, t) for t in textos])

    def embed_query(self, texto: str) -> list[float]:
        return self.base.embed_query(self._com(self.PREFIXO_CONSULTA, texto))


def obter_embeddings() -> Embeddings:
    """Instância única do modelo de embeddings (carregada 1x por processo)."""
    global _EMBEDDINGS_CACHE
    if _EMBEDDINGS_CACHE is None:
        base = HuggingFaceEmbeddings(model_name=MODELO_EMBEDDING)
        _EMBEDDINGS_CACHE = EmbeddingsComPrefixo(base) if embedding_prefixos_ativo() else base
    return _EMBEDDINGS_CACHE


def reindexar_solicitado() -> bool:
    """REINDEXAR=1 ./.venv/bin/python index.py — default: off."""
    return os.environ.get("REINDEXAR", "").strip().lower() in {"1", "true", "sim", "yes", "on"}


def _tamanho_vetor(cliente: QdrantClient, colecao: str) -> int:
    """Dimensão dos vetores de uma coleção (anônima ou nomeada)."""
    vetores = cliente.get_collection(colecao).config.params.vectors
    if isinstance(vetores, dict):
        vetores = next(iter(vetores.values()))
    return vetores.size


def garantir_colecao_historico(cliente: QdrantClient) -> None:
    """Cria (ou valida) a coleção de sessões arquivadas, idempotente.

    O tamanho do vetor vem da coleção principal; se ela ainda não existir
    (primeira execução), usa a dimensão dos embeddings atuais — o mesmo
    valor que o langchain usará ao criar a principal. Divergência de tamanho
    (troca de modelo de embedding) recria a coleção: vetor incompatível não
    tem como ser recuperado. O REINDEXAR=1 NÃO mexe aqui (dado derivado).
    """
    embeddings = obter_embeddings()
    existentes = [c.name for c in cliente.get_collections().collections]
    tamanho: int | None = None
    if COLECAO in existentes:
        tamanho = _tamanho_vetor(cliente, COLECAO)

    if COLECAO_HISTORICO in existentes:
        atual = _tamanho_vetor(cliente, COLECAO_HISTORICO)
        if tamanho is None or atual == tamanho:
            return
        cliente.delete_collection(COLECAO_HISTORICO)
        print(f"⚠️  '{COLECAO_HISTORICO}' tinha {atual} dims (esperado {tamanho}) — recriando.")

    if tamanho is None:
        tamanho = len(embeddings.embed_query("probe"))
    cliente.create_collection(
        collection_name=COLECAO_HISTORICO,
        vectors_config=models.VectorParams(size=tamanho, distance=models.Distance.COSINE),
    )
    print(f"📚 Coleção '{COLECAO_HISTORICO}' pronta ({tamanho} dims, coseno) — memória de longo prazo.")


def preparar_colecao(
    conexao: dict,
    chunks: list[Document],
    cliente: QdrantClient | None = None,
) -> QdrantVectorStore:
    """Apaga (so se REINDEXAR=1), carrega ou indexa a colecao.

    `cliente` opcional: quando informado pelo chat, é o cliente ÚNICO da
    sessão (o Qdrant embutido só admite um client aberto por path) e ele
    também vira o client da store. Sem ele, o comportamento é o de antes.
    """
    embeddings = obter_embeddings()
    proprio = cliente is None
    if proprio:
        cliente = QdrantClient(**conexao)
    try:
        existentes = [c.name for c in cliente.get_collections().collections]
        total_pontos = 0
        if COLECAO in existentes:
            total_pontos = cliente.get_collection(COLECAO).points_count
        if reindexar_solicitado() and COLECAO in existentes:
            cliente.delete_collection(COLECAO)
            print(f"🗑️  REINDEXAR=1 — coleção '{COLECAO}' apagada ({total_pontos} pontos).")
            existentes.remove(COLECAO)
        # Segunda coleção (sessões arquivadas) validada na mesma janela do client.
        garantir_colecao_historico(cliente)
    finally:
        if proprio and hasattr(cliente, "close"):
            cliente.close()

    if COLECAO in existentes:
        print(f"⚡ Coleção '{COLECAO}' já existe com {total_pontos} pontos — carregando...")
        print("   Para reindexar do zero: REINDEXAR=1 ./.venv/bin/python index.py")
        if not proprio:
            return QdrantVectorStore(
                client=cliente, collection_name=COLECAO, embedding=embeddings
            )
        return QdrantVectorStore.from_existing_collection(
            embedding=embeddings,
            collection_name=COLECAO,
            **conexao,
        )

    print(f"📦 Criando coleção '{COLECAO}' com {len(chunks)} blocos...")
    if not proprio:
        dim = len(embeddings.embed_query("probe"))
        cliente.create_collection(
            collection_name=COLECAO,
            vectors_config=models.VectorParams(size=dim, distance=models.Distance.COSINE),
        )
        store = QdrantVectorStore(
            client=cliente, collection_name=COLECAO, embedding=embeddings
        )
        store.add_documents(chunks)
        return store
    return QdrantVectorStore.from_documents(
        documents=chunks,
        embedding=embeddings,
        collection_name=COLECAO,
        **conexao,
    )


def _filtrar_fragmentos_preco(docs: list[Document]) -> list[Document]:
    """Remove chunks que só têm preço isolado (fragmento órfão de tabela)."""
    validos = []
    for doc in docs:
        texto = doc.page_content.lower()
        tem_preco = "t$" in texto or "preço" in texto or "preco" in texto
        tem_descricao = any(p in texto for p in
            ["descrição", "efeito", "restaura", "recupere", "cura", "mana",
             "ação", "acao", "uso", "consum", "bebe", "aplic"])
        if tem_preco and not tem_descricao:
            continue
        validos.append(doc)
    return validos or docs


# Limiares padrão por reranker. Cada provedor tem escala de score própria,
# então o corte pós-rerank usa o valor do reranker que PRODUZIU os scores
# (recuperar() lê compressor.ultimo_modo e chama limiar_padrao()). "voyage"
# fica declarado desde já (chave já no .env; reranker ainda não implementado).
LIMIARES_PADRAO = {
    "voyage": 0.60,
    "cohere": 0.70,
    "flashrank": 0.35,
}

# ultimo_modo (CascataReranker) -> chave de LIMIARES_PADRAO. Modos sem score
# ("desligado", "ensemble_fallback") não entrão aqui: sem score não há corte.
_CHAVES_LIMIAR_MODO = {
    "flashrank": "flashrank",
    "cohere": "cohere",
    "cohere_escalado": "cohere",
    "voyage": "voyage",
}


def limiar_padrao(modo: str | None) -> float | None:
    """Corte padrão pós-rerank para o reranker que produziu os scores.

    `modo` é o `compressor.ultimo_modo` ("flashrank", "cohere",
    "cohere_escalado", "voyage", "desligado", "ensemble_fallback"). Modo
    desconhecido/sem rerank devolve None — sem score, não há o que cortar.
    """
    chave = _CHAVES_LIMIAR_MODO.get((modo or "").strip().lower())
    return LIMIARES_PADRAO[chave] if chave else None


def limiar_relevancia() -> float | None:
    """LIMIAR_RELEVANCIA do ambiente (ex.: 0.70) — ausente/0/lixo: desligado.

    Corta candidatos pelo score de relevância do rerank DEPOIS que ele roda,
    evitando encher a janela de contexto com trecho irrelevante. Ausente ou
    inválido, `recuperar()` cai no default do reranker que rodou
    (`limiar_padrao()`); um valor positivo explícito vence esse default.
    """
    bruto = os.environ.get("LIMIAR_RELEVANCIA", "").strip().replace(",", ".")
    try:
        valor = float(bruto)
    except ValueError:
        return None
    return valor if valor > 0 else None


def _aplicar_limiar(docs: list[Document], limiar: float | None) -> list[Document]:
    """Mantém só docs com relevance_score >= limiar; sem limiar, devolve intacto.

    Doc sem score conta como 0 (não passou no corte). Se NADA passar, o
    resultado é vazio mesmo — retorno vazio é sinal honesto de que a busca
    não achou nada relevante (melhor que encher o contexto com lixo).
    """
    if not limiar:
        return docs
    return [d for d in docs
            if (d.metadata.get("relevance_score") or 0) >= limiar]


def limiar_confianca_flashrank() -> float:
    """LIMIAR_CONFIANCA_FLASHRANK (default LIMIARES_PADRAO["flashrank"]).

    Top-1 do FlashRank abaixo desse score considera o resultado ambíguo e a
    cascata escala para o Cohere. Um "0" explícito também cai no default
    (nunca escalonar não é objetivo desta variável — use RERANK=flashrank).
    """
    bruto = os.environ.get("LIMIAR_CONFIANCA_FLASHRANK", "").strip().replace(",", ".")
    try:
        valor = float(bruto)
    except ValueError:
        return LIMIARES_PADRAO["flashrank"]
    return valor if valor > 0 else LIMIARES_PADRAO["flashrank"]


def reranker_ativo() -> str:
    """Modo do RERANK do ambiente (auto, flashrank, cohere, bge, voyage, desligado).

    Sem RERANK explícito: `auto` (FlashRank, o da v1) ou, com ARQUITETURA=v2, o `bge`
    multilíngue — o FlashRank em inglês derrubava alvos certos (caso do Grifo)."""
    padrao = "bge" if os.environ.get("ARQUITETURA", "").strip().lower() == "v2" else "auto"
    return os.environ.get("RERANK", "").strip().lower() or padrao


def modo_estrategia() -> str:
    """'baseline' (default), 'hyde' ou 'decompor' — opt-in pela env ESTRATEGIA."""
    valor = os.environ.get("ESTRATEGIA", "").strip().lower()
    return valor if valor in {"baseline", "hyde", "decompor"} else "baseline"


# ---------------------------------------------------------------------------
# Fidelidade à base: citações Nome [Fonte] (métrica do avaliar + rodapé do chat)
# ---------------------------------------------------------------------------
# Citações no formato exigido pelo SYSTEM_PROMPT: Nome [Fonte] — ex.:
# "Caído [Condições > Tormenta20 - Jogo do Ano]". A fonte entre colchetes é o
# que liga a resposta ao contexto (formato genérico de domínio, sem siglas).
PADRAO_CITACAO = re.compile(r"\[([^\]]{3,60})\]")


def normalizar(texto: str) -> str:
    """Minúsculas e sem acento, para casar 'Caído' == 'caido' == 'Caido'."""
    t = unicodedata.normalize("NFKD", str(texto).lower())
    return "".join(c for c in t if not unicodedata.combining(c))


def citacoes_em(texto: str) -> set[str]:
    """Fontes citadas no formato Nome [Fonte] (normalizadas)."""
    return {normalizar(c) for c in PADRAO_CITACAO.findall(texto)}


# Carimbo do guard da Regra 2: anexado à entrada quando a 1ª geração saiu
# sem nenhuma citação — cobre resposta afirmativa E recusa (que deve citar
# as fontes consultadas, não ficar "n/a").
AVISO_CITACAO = (
    "\n\n[INSTRUÇÃO OBRIGATÓRIA: sua resposta saiu sem NENHUMA citação. "
    "A saída DEVE conter pelo menos UMA citação no formato exato "
    "Nome [Tabela > Fonte] copiada literalmente do contexto. "
    "Reescrever em prosa sem esse formato é INVÁLIDO. "
    "Exemplo de saída VÁLIDA: 'A condição Caído é descrita em "
    "[Condições > Tormenta20 - Jogo do Ano].' "
    "Exemplo de saída INVÁLIDA: 'Segundo o Compêndio T20, a condição "
    "Caído impede movimento.' (prosa sem colchete = inválida). "
    "Reescreva PRESERVANDO as informações úteis e ADICIONE as citações "
    "correspondentes às fontes do contexto. "
    "É proibido afirmar sem citação; NUNCA emita recusa se a informação "
    "estiver presente nos trechos — só recuse se o contexto realmente "
    "não contiver a regra, citando as fontes consultadas.]"
)


def aviso_reparo(fora: set[str], citacoes_contexto: set[str]) -> str:
    """Carimbo da 2ª passada: as citações `fora` não existem no contexto.

    Lista as inválidas E as fontes realmente presentes — o modelo reescreve
    a síntese PRESERVANDO as informações úteis do texto original e trocando
    APENAS as citações inválidas pelas fontes do contexto, SEM refazer a
    busca (mesmo contexto da 1ª passada). Recusa só quando a informação
    realmente não está nos trechos (cláusula condicional — na mq5 a versão
    antiga induziu recusa indevida na 64 com a magia no contexto).
    """
    invalidas = ", ".join(f"[{c}]" for c in sorted(fora))
    validas = ", ".join(f"[{c}]" for c in sorted(citacoes_contexto))
    return (
        f"\n\n[INSTRUÇÃO OBRIGATÓRIA: suas citações {invalidas} NÃO existem "
        f"no contexto. Mantenha as informações úteis do texto original e "
        f"corrija APENAS as citações: substitua cada fonte inválida pelas "
        f"fontes presentes no contexto ({validas or '(nenhuma)'}), copiadas "
        f"literalmente. É proibido afirmar sem citação; NUNCA emita recusa "
        f"se a informação estiver presente nos trechos — só recuse se o "
        f"contexto realmente não contiver a regra, citando as fontes "
        f"consultadas.]"
    )


def resposta_sem_citacoes(resposta: str) -> bool:
    """Resposta não vazia sem NENHUMA citação [...] — gatilho do guard.

    Vazio não conta: é falha de geração, tratada pelos chamadores.
    """
    texto = (resposta or "").strip()
    return bool(texto) and not citacoes_em(texto)

def exigir_citacoes(gerar, entrada: str, contexto: str | None = None) -> str:
    """Guard da Regra 2 simplificado: limite estrito de 2 chamadas (1 original + 1 correção)."""
    resposta = gerar(entrada)
    
    if not resposta_sem_citacoes(resposta):
        if contexto is not None:
            _, fora = partir_citacoes(resposta, contexto)
            if fora:
                # Citação alucinada: tenta reparar UMA única vez
                return gerar(entrada + aviso_reparo(fora, citacoes_em(contexto)))
        return resposta
    
    return gerar(entrada + AVISO_CITACAO)

LINHA_PROVENIENCIA = re.compile(r"^\[([^\]]{3,60})\]\s*$")
TITULO_MARKDOWN = re.compile(r"^# (.+)$")


def titulos_de_entidade(contexto: str) -> set[str]:
    """Pares 'entidade > fonte' dos títulos markdown ('# Nome') de cada chunk.

    O chunk abre com '[Tabela > Fonte]' e traz a entidade como '# Nome'; o
    modelo muitas vezes cita '[Nome > Fonte]' (casos 01/19/20/23/26/50 da
    rodada fr_l12_posguard). A citação resolve para o chunk real e vale como
    fundamentada. Título antes de qualquer proveniência não é parado (não há
    fonte para amarrar — citação solta continuaria 0.0).
    """
    titulos: set[str] = set()
    fonte = ""
    for linha in (contexto or "").splitlines():
        prov = LINHA_PROVENIENCIA.match(linha)
        if prov:
            _, sep, f = normalizar(prov.group(1)).rpartition(" > ")
            fonte = f if sep else ""
            continue
        tit = TITULO_MARKDOWN.match(linha)
        if tit and fonte:
            titulos.add(f"{normalizar(tit.group(1))} > {fonte}")
    return titulos


def _fundamentada(citacao: str, c_ctx: set[str],
                  c_titulos: set[str] = frozenset()) -> bool:
    """Citação amarra ao contexto por igualdade ou contenção bidirecional.

    Cobre as três falhas reais da avaliação sem mascarar alucinação: prefixo
    de entidade colado pelo modelo ('agarrado > condicoes > …'), fonte
    truncada ('alquimicos > tormenta20') e caminho que é o TÍTULO da entidade
    ('caido > tormenta20 - jogo do ano' com o chunk '# Caído' no contexto —
    vale se a fonte do título casar, senão não). Fonte que não se relaciona
    com nenhuma do contexto continua não fundamentada (0%).
    """
    if citacao in c_ctx or citacao in c_titulos:
        return True
    return any(citacao in c or c in citacao for c in c_ctx | c_titulos)


def partir_citacoes(resposta: str, contexto: str) -> tuple[set[str], set[str]]:
    """(fundamentadas, fora) com o MESMO matching do groundedness.

    A avaliação grava os dois conjuntos no registro; sem esta partição o
    JSON oficial se contradizia (ground 100% com 'citação fora' na mesma
    query, ex.: caminho = título da entidade).
    """
    c_ctx = citacoes_em(contexto)
    c_titulos = titulos_de_entidade(contexto)
    c_resp = citacoes_em(resposta)
    fund = {c for c in c_resp if _fundamentada(c, c_ctx, c_titulos)}
    return fund, c_resp - fund


def groundedness(resposta: str, contexto: str) -> float | None:
    """Fração das citações da resposta amarradas ao contexto.

    None: resposta VAZIA (falha de geração — n/a legítimo). Resposta não
    vazia sem citação nenhuma devolve 0.0: não fundamentada, não n/a.
    """
    if not (resposta or "").strip():
        return None
    c_resp = citacoes_em(resposta)
    if not c_resp:
        return 0.0
    c_ctx = citacoes_em(contexto)
    c_titulos = titulos_de_entidade(contexto)
    ok = sum(1 for c in c_resp if _fundamentada(c, c_ctx, c_titulos))
    return ok / len(c_resp)


def linha_ground(resposta: str, docs: list) -> str:
    """Rodapé do chat: 'ground: 89% (8/9 citações no contexto)'."""
    if not (resposta or "").strip():
        return "ground: n/a (sem resposta)"
    c_resp = citacoes_em(resposta)
    if not c_resp:
        return "ground: 0% (resposta sem citações)"
    contexto = "\n".join(d.page_content for d in docs)
    c_ctx = citacoes_em(contexto)
    c_titulos = titulos_de_entidade(contexto)
    ok = sum(1 for c in c_resp if _fundamentada(c, c_ctx, c_titulos))
    return (f"ground: {ok / len(c_resp):.0%} "
            f"({ok}/{len(c_resp)} citações no contexto)")


# ---------------------------------------------------------------------------
# Recuperacao hibrida + rerank
# ---------------------------------------------------------------------------
def _documento_hipotetico_valido(texto: str) -> bool:
    """O HipDoc veio utilizavel? (nao-e-pergunta, nao-recusa, nao-lixo curto)."""
    t = (texto or "").strip()
    return (
        len(t) >= 30
        and not t.endswith("?")
        and not e_recusa(t)
        and not t.lower().startswith(("quoting", "resposta:"))
    )


def gerar_documento_hipotetico(llm, consulta: str, cache: dict | None = None) -> str:
    """HyDE: documento hipotético que responderia `consulta` (cacheado por query).

    Usa a mesma cascata gratuita de modelos do resto do sistema. Saída
    inválida (recusa/pergunta/lixo) pula para o próximo modelo; falha total
    devolve "": o chamador busca pela própria pergunta — degradar para a
    busca normal é melhor que travar a etapa de recuperação.
    """
    cache = cache if cache is not None else {}
    cached = cache.get(consulta)
    if isinstance(cached, str) and _documento_hipotetico_valido(cached):
        return cached

    cadeia = PROMPT_HYDE | llm
    for modelo in MODELOS_GRATUITOS:
        trocar_modelo(llm, modelo)
        for _ in range(2):
            try:
                texto = cadeia.invoke({"consulta": consulta}).content.strip()
            except Exception as e:  # noqa: BLE001 — cascata de LLM: qualquer erro cai no próximo modelo
                if e_transitorio(e):
                    time.sleep(5)
                    continue
                break  # cota/modelo/genérica: teste o próximo modelo
            if _documento_hipotetico_valido(texto):
                cache[consulta] = texto
                return texto
            break  # saída inválida: não repete o mesmo modelo à toa
    return ""


MODELO_BGE = "BAAI/bge-reranker-v2-m3"   # multilíngue, Apache-2.0, ~2,3 GB (baixa na 1ª vez)
BGE_MAX_LENGTH = 512                     # tokens por par (pergunta + trecho); o resto é truncado
BGE_THREADS_PADRAO = 8                   # o resto do projeto limita a 2; o chat real aguenta mais


def _carregar_cross_encoder(nome: str, max_length: int, threads: int):
    """Carrega o cross-encoder (import e peso só na 1ª pergunta; isolado para os testes)."""
    import torch
    from sentence_transformers import CrossEncoder
    torch.set_num_threads(threads)
    return CrossEncoder(nome, max_length=max_length)


class CrossEncoderRerank(BaseDocumentCompressor):
    """Reranker multilíngue local (bge-reranker-v2-m3) — flag `RERANK=bge`.

    O FlashRank padrão é ms-marco em INGLÊS: com perguntas em português ele derrubou
    alvos certos (caso do Grifo) e dá notas pouco separadas. Aqui um cross-encoder
    multilíngue lê (pergunta, trecho) e dá uma nota de 0 a 1. É bem mais pesado que o
    FlashRank (568M de parâmetros contra ~33M): cada pergunta leva mais tempo de CPU.
    O corte por nota não é aplicado (a escala não foi calibrada); vale só o `top_n`.
    """

    model: str = MODELO_BGE
    top_n: int = 12
    max_length: int = BGE_MAX_LENGTH
    batch_size: int = 16
    _modelo: object = PrivateAttr(default=None)

    def compress_documents(self, documents, query, callbacks=None):
        docs = list(documents)
        if not docs:
            return []
        if self._modelo is None:
            threads = int(os.environ.get("RERANK_THREADS", BGE_THREADS_PADRAO))
            self._modelo = _carregar_cross_encoder(self.model, self.max_length, threads)
        scores = self._modelo.predict([(query, d.page_content) for d in docs],
                                      batch_size=self.batch_size, show_progress_bar=False)
        ordem = sorted(range(len(docs)), key=lambda i: (-float(scores[i]), i))
        return [Document(page_content=docs[i].page_content,
                         metadata={**docs[i].metadata, "relevance_score": float(scores[i])})
                for i in ordem[: self.top_n]]


class RecuperadorDensoHyDE(BaseRetriever):
    """Leg densa do ensemble buscando pelo VETOR do documento hipotético.

    A LLM é chamada uma vez por query (resultado guardado em `cache`, que o
    avaliar.py pode persistir). Se a geração falhar, a busca cai para a
    própria pergunta — isto é, degrada para a busca densa normal.
    """

    vectorstore: Any
    llm: Any = None
    k: int = 50
    cache: dict = Field(default_factory=dict)

    def _get_relevant_documents(self, query: str, *, run_manager=None) -> list[Document]:
        llm = self.llm or criar_llm()
        hipdoc = gerar_documento_hipotetico(llm, query, self.cache)
        alvo = hipdoc or query
        return self.vectorstore.similarity_search(alvo, k=self.k)


def _voyage_rerank_api(
    query: str, documentos: list[str], model: str, api_key: str,
    timeout: float = 60.0,
) -> list[dict]:
    """POST /v1/rerank da Voyage; devolve `[{index, relevance_score}]`.

    A API não aceita `top_n` no corpo (HTTP 400): o corte para `top_n` é
    local, em `VoyageRerank.compress_documents`. Chave ausente é erro de
    uso (`ValueError`); falha de rede/HTTP sobe como está — `recuperar()`
    captura e cai no `ensemble_fallback`.
    """
    if not api_key:
        raise ValueError("VOYAGE_API_KEY ausente no ambiente")
    corpo = json.dumps(
        {"query": query, "documents": documentos, "model": model}
    ).encode("utf-8")
    requisicao = urllib.request.Request(
        URL_VOYAGE_RERANK,
        data=corpo,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(requisicao, timeout=timeout) as resposta:
        return json.loads(resposta.read())["data"]


class VoyageRerank(BaseDocumentCompressor):
    """Reranker Voyage AI (multilíngue) — flag experimental `RERANK=voyage`.

    Alternativa multilíngue ao FlashRank ms-marco (inglês) para o corpus
    em pt-BR. A API devolve score para TODOS os documentos; ordena por
    `relevance_score` decrescente e corta em `top_n` localmente. Sem chave
    (`VOYAGE_API_KEY`) ou em erro, levanta — `recuperar()` degrada para a
    ordem do ensemble (o mesmo fallback do Cohere).
    """

    model: str = MODELO_VOYAGE
    top_n: int = 12
    timeout: float = 60.0

    def compress_documents(self, documents, query, callbacks=None):
        docs = list(documents)
        if not docs:
            return []
        api_key = os.environ.get("VOYAGE_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError(
                "VOYAGE_API_KEY ausente (RERANK=voyage exige a chave)"
            )
        dados = _voyage_rerank_api(query, [d.page_content for d in docs],
                                   self.model, api_key, self.timeout)
        dados = sorted(dados, key=lambda d: d["relevance_score"], reverse=True)
        saida: list[Document] = []
        for item in dados[: self.top_n]:
            original = docs[item["index"]]
            saida.append(Document(
                page_content=original.page_content,
                metadata={
                    **original.metadata,
                    "relevance_score": item["relevance_score"],
                },
            ))
        return saida


class CascataReranker(BaseDocumentCompressor):
    """Cascata inteligente: FlashRank local → escalada Cohere por confiança.

    Primário custa zero e roda em CPU local; se o top-1 dele ficar abaixo de
    `limiar_confianca` (LIMIAR_CONFIANCA_FLASHRANK, default 0.35), o resultado
    é considerado ambíguo e o `secundario` (Cohere) reordena os MESMOS
    candidatos. Se o secundário falhar (cota/queda), mantém o resultado do
    primário — a escalada nunca piora o que já existia. Sem `secundario`,
    atua como reranker único (`nome_primario` vira o `ultimo_modo`);
    `primario=None` é o modo desligado (pass-through, sem score).

    `ultimo_modo` ("flashrank", "cohere_escalado", "cohere", "desligado";
    None enquanto não roda, "ensemble_fallback" se o primário estourar em
    `recuperar`) é o que o `avaliar.py` grava como `reranker_usado`.

    `top_n` é propriedade: `recuperar()` muta o valor para o tamanho dos
    candidatos antes de comprimir e restaura depois — o setter repassa aos
    dois filhos para o Cohere e o FlashRank devolverem o mesmo corte.
    """

    primario: BaseDocumentCompressor | None = None
    secundario: BaseDocumentCompressor | None = None
    nome_primario: str = "flashrank"
    limiar_confianca: float = LIMIARES_PADRAO["flashrank"]
    ultimo_modo: str | None = None
    _top_n: int = PrivateAttr(default=8)

    @property
    def top_n(self) -> int:
        return self._top_n

    @top_n.setter
    def top_n(self, valor: int) -> None:
        self._top_n = valor
        if self.primario is not None:
            self.primario.top_n = valor
        if self.secundario is not None:
            self.secundario.top_n = valor

    def compress_documents(self, candidatos, query, callbacks=None):
        self.ultimo_modo = None
        if self.primario is None:
            self.ultimo_modo = "desligado"
            return list(candidatos)
        ranked = list(self.primario.compress_documents(
            candidatos, query, callbacks=callbacks))
        if self.secundario is None:
            self.ultimo_modo = self.nome_primario
            return ranked
        score_top1 = (ranked[0].metadata.get("relevance_score")
                      if ranked else None)
        if score_top1 is not None and score_top1 >= self.limiar_confianca:
            self.ultimo_modo = "flashrank"
            return ranked
        exibicao = f"{score_top1:.2f}" if score_top1 is not None else "n/d"
        print(f"⚠️ FlashRank com baixa confiança ({exibicao} < "
              f"{self.limiar_confianca:.2f}). Escalando para Cohere...")
        try:
            reordenados = list(self.secundario.compress_documents(
                candidatos, query, callbacks=callbacks))
        except Exception as erro:  # noqa: BLE001 — degradação: mantém o FlashRank
            print(f"⚠️ escalada para Cohere falhou ({type(erro).__name__}) — "
                  "mantendo resultado do FlashRank")
            self.ultimo_modo = "flashrank"
            return ranked
        self.ultimo_modo = "cohere_escalado"
        return reordenados


def criar_reranker(tipo: str | None = None) -> CascataReranker:
    """Monta o compressor do retriever conforme a flag RERANK (default: auto).

    - auto/cascata: FlashRank local primeiro; top-1 abaixo de
      LIMIAR_CONFIANCA_FLASHRANK escala para o Cohere (falha dele mantém o
      resultado do FlashRank);
    - flashrank: só o local, nunca escalona;
    - cohere: só a API (comportamento legado pré-FlashRank);
    - bge: cross-encoder multilíngue local bge-reranker-v2-m3 (mais lento, sem API);
    - voyage: só a API Voyage multilíngue (flag experimental da T3);
    - desligado: pass-through na ordem do ensemble, sem score (limiar fica
      sem efeito);

    Valor fora desses levanta `ValueError`.
    """
    modo = (tipo if tipo is not None else reranker_ativo()).strip().lower()
    top_n = 12
    if modo in ("auto", "cascata"):
        cascata = CascataReranker(
            primario=FlashrankRerank(top_n=top_n, model=MODELO_FLASHRANK),
            secundario=CohereRerank(top_n=top_n, model=MODELO_RERANK),
            limiar_confianca=limiar_confianca_flashrank(),
            nome_primario="flashrank",
        )
    elif modo == "flashrank":
        cascata = CascataReranker(
            primario=FlashrankRerank(top_n=top_n, model=MODELO_FLASHRANK),
            nome_primario="flashrank",
        )
    elif modo == "cohere":
        cascata = CascataReranker(
            primario=CohereRerank(top_n=top_n, model=MODELO_RERANK),
            nome_primario="cohere",
        )
    elif modo == "bge":
        cascata = CascataReranker(
            primario=CrossEncoderRerank(top_n=top_n),
            nome_primario="bge",
        )
    elif modo == "voyage":
        cascata = CascataReranker(
            primario=VoyageRerank(top_n=top_n),
            nome_primario="voyage",
        )
    elif modo == "desligado":
        cascata = CascataReranker(primario=None, nome_primario="nenhum")
    else:
        raise ValueError(
            f"RERANK desconhecido: {modo!r} "
            "(use auto, flashrank, cohere, bge, voyage ou desligado)"
        )
    cascata.top_n = top_n  # sincroniza wrapper e filhos
    return cascata


def montar_retriever(
    chunks: list[Document],
    conexao: dict | None = None,
    verbose: bool = True,
    cliente: QdrantClient | None = None,
    estrategia: str = "hibrida",
    llm=None,
) -> ContextualCompressionRetriever:
    """Qdrant -> BM25 -> ensemble 0.5/0.5 -> reranker (CascataReranker).

    `estrategia` (Passo 2): "hibrida" (default) busca denso com a própria
    pergunta; "hyde" busca denso pelo documento hipotético gerado pela LLM
    (`llm` — se None, cria a cascata gratuita sob demanda).

    O reranker vem de `criar_reranker()` (flag RERANK): auto = FlashRank
    local com escalada Cohere por confiança; flashrank/cohere/desligado
    trocam o modo sem mudar o resto da pilha.
    """
    if estrategia not in ("hibrida", "hyde"):
        raise ValueError(
            f"estrategia desconhecida: {estrategia!r} (use 'hibrida' ou 'hyde')"
        )
    if conexao is None:
        conexao = escolher_conexao_qdrant()

    if verbose:
        print("Configurando embeddings multilingues locais...")
    vectorstore = preparar_colecao(conexao, chunks, cliente=cliente)

    if estrategia == "hyde":
        if verbose:
            print("Estratégia HyDE: leg densa busca pelo documento hipotético...")
        retriever_vetorial = RecuperadorDensoHyDE(vectorstore=vectorstore, llm=llm)
    else:
        retriever_vetorial = vectorstore.as_retriever(search_kwargs={"k": 50})

    if verbose:
        print("Criando índice de termos exatos (BM25)...")
    retriever_palavra_chave = BM25Retriever.from_documents(chunks)
    retriever_palavra_chave.k = 3 # Define quantos recortes exatos ele vai buscar

    retriever_hibrido = EnsembleRetriever(
        retrievers=[retriever_vetorial, retriever_palavra_chave],
        weights=[0.5, 0.5],
    )

    reranker = criar_reranker()
    if verbose:
        print("Configurando o Filtro de Qualidade (Reranker)...")
        if reranker.secundario is not None:
            print(f"  modo: {reranker_ativo()} — FlashRank local, escalada "
                  f"Cohere se top-1 < {reranker.limiar_confianca:.2f}")
        elif reranker.primario is None:
            print("  modo: desligado — ordem do ensemble, sem score")
        else:
            print(f"  modo: {reranker_ativo()} — {reranker.nome_primario}")
    return ContextualCompressionRetriever(
        base_compressor=reranker,
        base_retriever=retriever_hibrido,
    )


def _diversificar(
    ranked: list[Document], top_n: int, cota_tabelas: int = 0
) -> list[Document]:
    """Top-`top_n` com no maximo 1 chunk por registro (Tabela+Nome).

    O rerank puro devolveva 2 chunks do mesmo registro (ex.: 'Habilidades'
    2x) e 3+ registros da mesma tabela (ex.: Deuses/Poderes), ocupando vagas
    que tiravam o alvo de cena (o doc '[Ameaças > ...]' do Basilisco ficava
    no rank 10; o registro com a entidade 'sucesso' na 12, no 9). Chunk
    repetido de um registro ja representado nao acrescenta nada a resposta;
    as vagas liberadas sao preenchidas em ordem de score.

    `cota_tabelas` (0 = desligada) garante no minimo N tabelas DISTINTAS:
    o melhor chunk de cada tabela ausente entra ANTES do preenchimento por
    score, mesmo estando fora do top — o rerank em ingles (ms-marco)
    enterrava tabelas de secao nos ranks 60+. Best-effort: pool com menos
    tabelas que a cota devolve o topo completo, sem crash.
    """
    vistos: set = set()
    prim: list[Document] = []   # 1o chunk por registro, ordem de score
    resto: list[Document] = []  # duplicatas, ordem de score
    for d in ranked:
        chave = (d.metadata.get("Tabela"), d.metadata.get("Nome"))
        if chave not in vistos:
            vistos.add(chave)
            prim.append(d)
        else:
            resto.append(d)

    sel_ids: set = set()
    if cota_tabelas > 0:
        tabelas: set = set()
        for d in prim:
            tabela = d.metadata.get("Tabela")
            if tabela in tabelas:
                continue
            tabelas.add(tabela)
            sel_ids.add(id(d))
            if len(tabelas) >= cota_tabelas:
                break

    for d in prim:
        if len(sel_ids) >= top_n:
            break
        sel_ids.add(id(d))

    sel = [d for d in prim if id(d) in sel_ids][:top_n]
    if len(sel) < top_n:
        sel.extend(resto[: top_n - len(sel)])
    return sel[:top_n]


# ---------------------------------------------------------------------------
# Filtros por metadados (comando /filtro do chat)
# ---------------------------------------------------------------------------
CHAVES_FILTRO = ("Tabela", "Fonte", "Tipo")

_PAR_FILTRO = re.compile(
    r"""(\w+)\s*=\s*(?:"([^"]*)"|'([^']*)'|(\S+))""",
    re.IGNORECASE,
)


def _sem_acento(texto: str) -> str:
    return normalizar(texto)


def parsear_filtros(texto: str) -> dict:
    """'tabela=Magias fonte="Tormenta20 - Jogo do Ano"' -> {'Tabela': 'Magias', ...}.

    Chave sem aspas aceita qualquer caixa (`fonte=` == `Fonte=`) e só vale se
    estiver em CHAVES_FILTRO; valor entre aspas aceita espaço. Token que não
    casa com `chave=valor` é ignorado (ex.: 'limpar' vira erro do chamador).
    """
    filtros: dict = {}
    for m in _PAR_FILTRO.finditer(texto):
        chave = next(
            (c for c in CHAVES_FILTRO if _sem_acento(c) == _sem_acento(m.group(1))),
            None,
        )
        if chave is None:
            continue
        valor = m.group(2) or m.group(3) or m.group(4) or ""
        if valor:
            filtros[chave] = valor.strip()
    return filtros


def aplicar_filtros(docs: list[Document], filtros: dict | None) -> list[Document]:
    """Mantem so os docs cuja metadata casa com TODOS os pares (caixa/acentos livres)."""
    if not filtros:
        return docs
    saida = []
    for d in docs:
        ok = True
        for chave, valor in filtros.items():
            atual = d.metadata.get(chave)
            if atual is None or _sem_acento(atual) != _sem_acento(valor):
                ok = False
                break
        if ok:
            saida.append(d)
    return saida


# Orçamento dinâmico de contexto: pergunta composta (2+ sub-queries do
# usuário) abre a janela do corte final para caber as múltiplas tabelas.
TOP_N_COMPOSTO = 15

# Cota mínima de tabelas distintas na seleção final de uma pergunta
# composta: o rerank (ms-marco, inglês) enterrava tabelas de seção nos
# ranks 60+; a cota puxa o melhor chunk de cada tabela ausente.
COTA_TABELAS_COMPOSTA = 5

# OBSERVAR=1: mostra pergunta, embedding da busca e cada chunk inteiro que vai para a síntese.
OBSERVAR = os.environ.get("OBSERVAR", "").strip().lower() in {"1", "true", "sim", "on"}


def _registro_inteiro(doc: Document) -> str:
    # a síntese recebe a janela de EXPANSAO_PAI_MAX; a observação mostra o registro todo
    prefixo = f"[{doc.metadata.get('Tabela', '')} > {doc.metadata.get('Fonte', '')}]\n"
    pai = _REGISTRO_PAI.get(_chave_pai(doc.metadata))
    if pai and doc.page_content.removeprefix(prefixo).strip() in pai:
        return prefixo + pai
    return doc.page_content


def observar_recuperacao(retriever, consulta: str, consulta_real: str | None,
                         docs: list[Document]) -> None:
    if not OBSERVAR:
        return
    print(f"\n[OBSERVAR] pergunta original: {consulta_real or consulta}")
    print(f"[OBSERVAR] pergunta reformulada (busca): {consulta}")
    try:
        vetor = retriever.base_retriever.retrievers[0].vectorstore.embeddings.embed_query(consulta)
        print(f"[OBSERVAR] embedding da busca: {len(vetor)} dimensões, "
              f"primeiros 5: {[round(x, 4) for x in vetor[:5]]}")
    except Exception as erro:  # noqa: BLE001 — observação não derruba a busca
        print(f"[OBSERVAR] embedding indisponível ({type(erro).__name__})")
    print(f"[OBSERVAR] {len(docs)} chunks para a síntese; mostrando os {min(4, len(docs))} melhores:")
    for i, doc in enumerate(docs[:4], 1):
        m = doc.metadata
        texto = _registro_inteiro(doc)
        print(f"\n--- chunk {i}/{len(docs)} | score={m.get('relevance_score', 0):.3f} | "
              f"{m.get('Tabela')} > {m.get('Nome')} | {m.get('Fonte')} | {len(texto)} chars")
        print(texto)


def _busca_filtrada(retriever, consulta: str, filtros: dict | None) -> list[Document]:
    """Vetor restrito pelo filtro do Qdrant (50 da tabela, não 50 gerais filtrados depois).

    O BM25 segue sem filtro no Qdrant e é filtrado aqui. Sem filtro, é a busca de sempre.
    """
    vetorial, lexical = retriever.base_retriever.retrievers
    condicao = (models.Filter(must=[models.FieldCondition(
        key=f"metadata.{k}", match=models.MatchValue(value=v)) for k, v in filtros.items()])
        if filtros else None)
    densos = vetorial.vectorstore.similarity_search(
        consulta, k=vetorial.search_kwargs.get("k", 50), filter=condicao)
    lexicais = aplicar_filtros(lexical.invoke(consulta), filtros)
    vistos, saida = set(), []
    for doc in densos + lexicais:
        if doc.page_content not in vistos:
            vistos.add(doc.page_content)
            saida.append(doc)
    return saida


def recuperar(
    retriever: ContextualCompressionRetriever,
    consulta: str,
    consulta_real: str | None = None,
    filtros: dict | None = None,
    limiar: float | None = None,
    decompor: bool = False,
) -> list[Document]:
    """Recall com as DUAS formulações; rerank só com a query ORIGINAL.

    Corte final dinâmico: o `top_n` configurado do reranker (12 na
    produção) para pergunta simples; `TOP_N_COMPOSTO` (15) quando a
    decomposição devolve 2+ sub-queries — a janela extra acomoda as
    múltiplas tabelas de uma pergunta multi-tópico.

    3 etapas, cada uma consertando a falha da anterior:
    1. ensemble com `consulta` + `consulta_real` — so a formulação tecnica
       deixava o registro real do Basilisco fora dos candidatos;
    2. rerank (CascataReranker) com a query ORIGINAL (`consulta_real`, quando
       existe e difere da reformulada; senao a propria `consulta`) — so a
       reformulada enterrava 'Dom do Psicopompo' na 19a posicao. O FlashRank
       usa ms-marco-MiniLM-L-12 (INGLES): com a query combinada
       `consulta + consulta_real` em portugues os pares certos e errados
       recebem nota praticamente igual e o alvo cai para as posicoes 12–31 —
       medido nas 61 queries da auditoria de 2026-10-06, cobertura media
       72,4% combinada contra 95,9% original (alvo na posicao 1; 24 ganhos e
       2 regressoes). A nota antiga sobre 'Perícias', 'Símbolo sagrado' e
       'Cavalo' era do Cohere, em outro contexto (Cohere ronda 99% com a
       combinada);
    3. `_diversificar` — 1 chunk por registro, liberando vaga pro alvo de 08
       sem tirar o alvo de 12/14.

    `filtros` (ex.: {'Tabela': 'Magias'}) corta os candidatos ANTES do rerank,
    cobrindo Qdrant e BM25 de uma vez; se o filtro zerar tudo, a busca segue
    sem ele (resposta ampla melhor que resposta vazia). `consulta_real` deve
    ser autossuficiente (sem anafórico do histórico). O corte DEPOIS do
    rerank, por score de relevância, tem precedência `limiar` (arg) >
    LIMIAR_RELEVANCIA (env) > LIMIARES_PADRAO do reranker que rodou
    (`limiar_padrao(ultimo_modo)`) > sem corte — e pode devolver lista vazia
    de propósito.
    Se o rerank falhar (cota do Cohere, queda da API), a busca segue na ordem
    do ensemble SEM rerank e o limiar é ignorado (não há score para cortar);
    o mesmo vale no modo RERANK=desligado. `compressor.ultimo_modo` registra
    o que aconteceu ("flashrank", "cohere_escalado", "cohere", "desligado",
    "ensemble_fallback") para o avaliar gravar como `reranker_usado`.
    `decompor=True` (opt-in, `ESTRATEGIA=decompor`) gera as sub-queries
    regra-based de `decompor_consulta()` (bypass em pergunta simples) e
    as une aos candidatos ANTES do rerank; o rerank continua só com a
    query original (bloco acima), o orçamento final expande para
    `TOP_N_COMPOSTO` quando há 2+ sub-queries e uma falha da
    decomposição vira busca normal (nunca piora).
    """
    busca = (lambda texto: _busca_filtrada(retriever, texto, filtros)) if filtros else retriever.base_retriever.invoke
    docs = busca(consulta)
    consulta_rerank = consulta
    if consulta_real and consulta_real.strip() and consulta_real != consulta:
        vistos = {d.page_content for d in docs}
        for extra in busca(consulta_real):
            if extra.page_content not in vistos:
                vistos.add(extra.page_content)
                docs.append(extra)
        consulta_rerank = consulta_real

    variantes: list[str] = []
    if decompor and consulta_rerank.strip():
        vistos = {d.page_content for d in docs}
        variantes = decompor_consulta(consulta_rerank)
        for variante in variantes:
            for extra in retriever.base_retriever.invoke(variante):
                if extra.page_content not in vistos:
                    vistos.add(extra.page_content)
                    docs.append(extra)

    filtrados = aplicar_filtros(docs, filtros)
    if filtrados:
        docs = filtrados

    compressor = retriever.base_compressor
    top_n = compressor.top_n or 8
    # Orçamento dinâmico: composta (2+ sub-queries) expande a janela;
    # simples mantém o configurado. O finally restaura SEMPRE o
    # configurado — o compressor é compartilhado entre queries.
    top_n_final = top_n if len(variantes) <= 1 else TOP_N_COMPOSTO
    cota_tabelas = COTA_TABELAS_COMPOSTA if len(variantes) > 1 else 0
    compressor.top_n = len(docs)
    try:
        ranked = compressor.compress_documents(docs, consulta_rerank)
        com_rerank = True
    except Exception as erro:  # noqa: BLE001 — fallback: rerank fora (cota/queda) não pode derrubar a busca
        print(f"⚠️  rerank indisponível ({type(erro).__name__}) — "
              "seguindo na ordem do ensemble (BM25+vetorial)")
        ranked, com_rerank = docs, False
        if hasattr(compressor, "ultimo_modo"):
            compressor.ultimo_modo = "ensemble_fallback"
    finally:
        compressor.top_n = top_n
    ranked = _filtrar_fragmentos_preco(ranked)
    # Limiar: argumento explícito > LIMIAR_RELEVANCIA (env) > default do
    # reranker que produziu os scores (LIMIARES_PADRAO[ultimo_modo]).
    if limiar is not None:
        efeito = limiar
    else:
        efeito = limiar_relevancia()
        if efeito is None:
            efeito = limiar_padrao(getattr(compressor, "ultimo_modo", None))
    tem_score = any(d.metadata.get("relevance_score") is not None
                    for d in ranked)
    if efeito and (not com_rerank or not tem_score):
        print("⚠️  limiar ignorado: sem relevance_score não há o que cortar")
        efeito = None
    ranked = _aplicar_limiar(ranked, efeito)
    # Parent-child: filho -> pai completo ANTES da diversificação (herda o
    # relevance_score do rerank; dedup/cota/preenchimento seguem valendo).
    ranked = _expandir_pais(ranked)
    final = _diversificar(ranked, top_n_final, cota_tabelas=cota_tabelas)
    observar_recuperacao(retriever, consulta, consulta_real, final)
    return final


def montar_cadeia_resposta(system_prompt: str, llm, com_historico: bool = False):
    """Só a síntese (prompt + stuff documents), SEM retriever.

    Quem ja buscou os docs (etapa 3 do chat) invoca direto com
    `{"input": <entrada do usuario>, "context": docs, ...}` — assim a busca
    fica livre para usar a pergunta reformulada enquanto a síntese responde a
    entrada REAL do usuario (formatos: 'liste em 3 colunas' etc.).

    `system_prompt` entra intacto (Regra anti-alucinação). O histórico, quando
    existe, vira apenas mensagens intermediárias para o tom do diálogo — nunca
    substitui nem altera o SYSTEM_PROMPT, nem injeta `{context}`.
    """
    mensagens = [("system", system_prompt)]
    if com_historico:
        mensagens.append(("placeholder", "{chat_history}"))
    mensagens.append(("human", "{input}"))

    prompt = ChatPromptTemplate.from_messages(mensagens)
    return create_stuff_documents_chain(llm, prompt)


def montar_rag_chain(retriever, system_prompt: str, llm, com_historico: bool = False):
    """Encadeia o retriever ao chain de resposta final.

    Usado pelo avaliar.py (one-shot: a MESMA pergunta alimenta busca e
    síntese). O chat (index.py) usa montar_cadeia_resposta.
    """
    cadeia = montar_cadeia_resposta(system_prompt, llm, com_historico)
    return create_retrieval_chain(retriever, cadeia)


# ---------------------------------------------------------------------------
# LLM
# ---------------------------------------------------------------------------
class ChatComFallback(BaseChatModel):
    """Um unico objeto LLM com tres bases: NVIDIA, Groq e OpenRouter, em ordem.

    `trocar_modelo()` so troca o campo `model_name`; quem escolhe a base/chave e
    o provedor dono daquele modelo. Assim quem ja segura o objeto (cadeias ja
    montadas: `PROMPT | llm`, `rag_chain`) continua valido sem remontar nada.
    """

    model_name: str = MODELOS_GRATUITOS[0]
    temperature: float = 0.3

    _ultimo_provedor: str | None = PrivateAttr(default=None)

    @property
    def _llm_type(self) -> str:
        return "com-fallback"

    @property
    def provedor(self) -> str:
        return PROVEDOR_DO_MODELO.get(self.model_name, "openrouter")

    def _cliente(self) -> ChatOpenAI:
        provedor = self.provedor
        if provedor != self._ultimo_provedor:
            if self._ultimo_provedor is not None:
                print(f"  🔁 LLM trocando de provedor: "
                      f"{self._ultimo_provedor} -> {provedor} ({self.model_name})")
            self._ultimo_provedor = provedor

        if provedor == "nvidia":
            variavel, base = "NVIDIA_API_KEY", URL_NVIDIA
        elif provedor == "groq":
            variavel, base = "GROQ_API_KEY", URL_GROQ
        else:
            variavel, base = "OPENROUTER_API_KEY", URL_OPENROUTER

        chave = os.environ.get(variavel, "").strip()
        if not chave:
            raise RuntimeError(f"{variavel} ausente (veja o .env)")
        extra: dict = {}
        if provedor == "nvidia":
            # Pensar na NVIDIA gera ~1.800 tokens de reasoning antes da
            # resposta e estourava o timeout em contexto grande; desligado,
            # responde em segundos com o content ja final.
            extra = {"extra_body": {"chat_template_kwargs": {"thinking": False}}}
        elif provedor == "groq" and self.model_name == "openai/gpt-oss-20b":
            # Sem isso o reasoning padrao estoura o cap de 2048 tokens de
            # saida do Groq e o content volta VAZIO (finish=length) — falha
            # silenciosa no RAG. low responde em ~0,3s com content final.
            extra = {"extra_body": {"reasoning_effort": "low"}}
        elif provedor == "groq" and self.model_name == "qwen/qwen3.8-27b":
            # OTPM do qwen no Free tier e ~1K tokens/min: sem teto proprio o
            # Groq avalia o output esperado e pode mandar 429 "Request too
            # large ... reduce max_tokens". 900 cabe na janela e ainda e
            # folga pra uma sintese em tabela/topicos.
            extra = {"max_tokens": 900}
        return ChatOpenAI(
            model_name=self.model_name,
            temperature=self.temperature,
            openai_api_base=base,
            openai_api_key=chave,
            # Free tier chega a travar >90s em modelo pesado; 120s cobre o
            # reasoning dos demais sem prender o fallback por muito tempo.
            request_timeout=120,
            max_retries=0,
            **extra,
        )

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return self._cliente()._generate(messages, stop=stop, **kwargs)

def criar_llm() -> ChatComFallback:
    """NVIDIA primeiro; se a cota/key falhar, a lista cai no Groq e depois no OpenRouter."""
    return ChatComFallback(model_name=MODELOS_GRATUITOS[0], temperature=0)


def trocar_modelo(llm, modelo: str) -> None:
    campo = "model" if "model" in type(llm).model_fields else "model_name"
    setattr(llm, campo, modelo)


_CACHE_DECOMPOR: dict[str, list[str]] = {}
LIMITE_VARIANTES = 3


def _variantes_utilizaveis(bruto: str, consulta: str) -> list[str]:
    """Até 3 queries úteis: limpa marcadores, quebra sub-questões (`;`), descarta eco."""
    saida: list[str] = []
    vistos = {consulta.strip().lower()}
    for linha in bruto.splitlines():
        for pedaco in linha.split(";"):
            limpa = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", pedaco).strip().strip('"“”')
            if len(limpa) < 8 or limpa.lower() in vistos:
                continue
            vistos.add(limpa.lower())
            saida.append(limpa)
            if len(saida) >= LIMITE_VARIANTES:
                return saida
    return saida


def decompor_consultas(consulta: str, llm=None) -> list[str]:
    """3 variações da query para ampliar recall; `[]` em qualquer falha.

    Opt-in: só é chamada quando quem recupera recebe `decompor=True`.
    Falha (cota, saída vazia, lixo) devolve [] — a busca segue com as
    formulações de sempre, nunca piora por causa da decomposição.
    """
    consulta = consulta.strip()
    if not consulta:
        return []
    if consulta in _CACHE_DECOMPOR:
        return list(_CACHE_DECOMPOR[consulta])
    try:
        cadeia = PROMPT_DECOMPOR | (llm or criar_llm())
        bruto = cadeia.invoke({"pergunta": consulta}).content
        if not isinstance(bruto, str) or not bruto.strip():
            raise ValueError("saída vazia")
        variantes = _variantes_utilizaveis(bruto, consulta)
    except Exception:  # noqa: BLE001 — opt-in: qualquer falha vira busca normal (nunca piora)
        variantes = []
    _CACHE_DECOMPOR[consulta] = variantes
    return list(variantes)


def reformular_pergunta(query_atual: str, chat_history: list, llm=None) -> str:
    """Reescreve a pergunta usando o diálogo, para a busca não depender de contexto.

    Sem histórico devolve a própria pergunta — zero chamadas de LLM, o que deixa
    o caminho do avaliar.py (one-shot) identico ao do chat.
    Qualquer falha OU saída inválida (`_reescrita_utilizavel`: card de resposta,
    eco multinlinha, texto sem formato de pergunta) devolve a pergunta original:
    é melhor buscar com a pergunta crua do que envenenar o ensemble com lixo.
    """
    if not chat_history:
        return query_atual

    llm = llm or criar_llm()
    cadeia = PROMPT_REFORMULACAO | llm

    for modelo in MODELOS_GRATUITOS:
        trocar_modelo(llm, modelo)
        for _ in range(2):
            try:
                reescrita = cadeia.invoke({
                    "chat_history": chat_history,
                    "input": query_atual,
                }).content.strip()
                if _reescrita_utilizavel(reescrita, query_atual):
                    return reescrita
                print(f"  Reformulação inválida ({reescrita[:40]!r}), nova tentativa...")
            except Exception as e:
                if e_cota_esgotada(e):
                    break
                elif e_transitorio(e):
                    time.sleep(5)
                elif e_modelo_indisponivel(e):
                    break
                else:
                    print(f"  Reformulação falhou ({type(e).__name__}): usando pergunta original")
                    return query_atual
    return query_atual


# ---------------------------------------------------------------------------
# Memoria de longo prazo: arquivamento de sessoes de campanha
# ---------------------------------------------------------------------------
def _formatar_historico(chat_history: list) -> str:
    """Pares Human/AIMessage viram linhas 'Usuário/Assistente:' pro arquivista."""
    linhas = []
    for m in chat_history:
        quem = "Usuário" if getattr(m, "type", "") == "human" else "Assistente"
        linhas.append(f"{quem}: {getattr(m, 'content', '')}")
    return "\n".join(linhas) or "(histórico vazio)"


def _como_lista(valor) -> list:
    """Coage o campo do JSON para list[str] sem inventar conteúdo."""
    if isinstance(valor, (list, tuple)):
        return [str(v).strip() for v in valor if str(v).strip()]
    if valor:
        return [str(valor).strip()]
    return []


def salvar_sessao_campanha(
    chat_history: list,
    relato_final: str,
    llm,
    embeddings,
    client_qdrant,
    origem: str = "auto",
) -> dict | None:
    """Resume a sessão (PROMPT_RESUMO_SESSAO) e arquiva na coleção de histórico.

    Nunca derruba a sessão: falha de LLM, JSON inválido ou Qdrant indisponível
    imprime o aviso e devolve None. `origem` fica na metadata p/ auditoria
    ("auto" no gatilho de fim de sessão, "manual" no /salvar).
    """
    cadeia = PROMPT_RESUMO_SESSAO | llm
    historico = _formatar_historico(chat_history)

    conteudo = ""
    for modelo in MODELOS_GRATUITOS:
        trocar_modelo(llm, modelo)
        for _ in range(2):
            try:
                conteudo = cadeia.invoke({
                    "historico": historico,
                    "relato": relato_final,
                }).content.strip()
                if e_recusa(conteudo):
                    raise RecusaTraducao(conteudo[:60])
                break
            except (RecusaTraducao, APIError, ConnectionError, TimeoutError,
                    ValueError, TypeError, KeyError) as e:
                if e_cota_esgotada(e) or e_modelo_indisponivel(e) or isinstance(e, RecusaTraducao):
                    break
                if e_transitorio(e):
                    time.sleep(5)
                    continue
                break
        if conteudo:
            break
    if not conteudo:
        print("   ⚠️  nenhum modelo gerou o resumo da sessão — arquivamento cancelado")
        return None

    # Aceita JSON puro, com cercas ```json ou embutido em texto — nunca assume.
    bruto = conteudo.strip()
    bruto = re.sub(r"^```(?:json)?\s*|\s*```$", "", bruto)
    inicio, fim = bruto.find("{"), bruto.rfind("}")
    if inicio >= 0 and fim > inicio:
        bruto = bruto[inicio:fim + 1]
    try:
        resumo = json.loads(bruto)
    except (ValueError, TypeError):
        print(f"   ⚠️  resumo fora de JSON válido ({bruto[:60]!r}) — arquivamento cancelado")
        return None

    campanha = str(resumo.get("campanha") or "").strip() or "(não informada)"
    desfecho = str(resumo.get("desfecho") or "").strip() or relato_final.strip()
    personagens = _como_lista(resumo.get("personagens"))
    assuntos = _como_lista(resumo.get("assuntos_tratados"))

    doc = Document(
        page_content=json.dumps(resumo, ensure_ascii=False, indent=2),
        metadata={
            "tipo": "sessao_campanha",
            "data": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "origem": origem,
            "campanha": campanha,
            "personagens": personagens,
            "assuntos_tratados": assuntos,
            "desfecho": desfecho,
        },
    )
    try:
        store = QdrantVectorStore(
            client=client_qdrant,
            collection_name=COLECAO_HISTORICO,
            embedding=embeddings,
        )
        store.add_documents([doc])
    except (APIError, ConnectionError, TimeoutError, ValueError, KeyError,
            TypeError, UnexpectedResponse) as e:
        print(f"   ⚠️  falha ao gravar no Qdrant ({type(e).__name__}) — sessão não arquivada")
        return None

    print(f"   📎 sessão arquivada em '{COLECAO_HISTORICO}' — campanha: {campanha[:70]!r}")
    return {
        "campanha": campanha,
        "personagens": personagens,
        "assuntos_tratados": assuntos,
        "desfecho": desfecho,
    }

# Marcadores explícitos de múltiplos tópicos (gatilho estrito de
# decomposição fora do caso de 2+ '?')
_RE_E_TAMBEM = re.compile(r"\be também\b", re.IGNORECASE)
_RE_E_QUAIS = re.compile(r"\be quais\b", re.IGNORECASE)
_RE_QUAL_E_QUAL = re.compile(r"\bqual\b[^?]*\be qual\b", re.IGNORECASE)


def decompor_consulta(consulta: str) -> list[str]:
    """Decompor pergunta composta fatiando o PRÓPRIO texto do usuário.

    - Pergunta simples (única intenção): retorna [consulta] — bypass
      rápido, zero LLM, busca original intacta.
    - Pergunta composta (2+ '?') ou com marcador multi-tópico explícito:
      as sub-queries são as cláusulas do próprio texto do usuário
      (teto de 3, na ordem de leitura). NUNCA injeta template fixo
      alheio à pergunta; com menos de 2 cláusulas válidas volta para
      [consulta] (fallback seguro — nunca piora).
    """
    consulta = consulta.strip()
    if not consulta:
        return []

    # ---- Bypass: pergunta simples (único tópico) ----
    if _eh_pergunta_simples(consulta):
        return [consulta]

    # ---- Fatiar o próprio texto nas cláusulas ----
    if consulta.count("?") >= 2:
        partes = consulta.split("?")
    else:
        partes = _fatiar_por_marcador(consulta)
    clausulas = _clausulas_validas(
        partes, com_interrogacao="?" in consulta
    )
    return clausulas if len(clausulas) >= 2 else [consulta]


def _eh_pergunta_simples(consulta: str) -> bool:
    """Heurística estrita de bypass: True = NÃO decompor.

    Decompor SOMENTE quando:
    - há 2+ pontos de interrogação ('Qual melhor classe? Qual melhor
      raça?'); OU
    - há marcador explícito de múltiplos tópicos ('e também', 'e quais',
      'qual ... e qual ...').

    Um 'e'/'ou' comum dentro de uma única pergunta NÃO decompõe — caso
    real da rodada fr_l12_multiquery: pergunta de magia com
    'e com lançamentos de magia?' que recebia templates de raça/alimento.
    """
    if consulta.count("?") >= 2:
        return False
    return not (
        _RE_E_TAMBEM.search(consulta)
        or _RE_E_QUAIS.search(consulta)
        or _RE_QUAL_E_QUAL.search(consulta)
    )


def _fatiar_por_marcador(consulta: str) -> list[str]:
    """Dividir a consulta no marcador multi-tópico explícito encontrado."""
    if _RE_E_TAMBEM.search(consulta):
        return _RE_E_TAMBEM.split(consulta)
    if _RE_E_QUAIS.search(consulta):
        return _RE_E_QUAIS.split(consulta)
    # 'qual X e qual Y' já validado em _eh_pergunta_simples
    return re.split(r"\s+e\s+", consulta, flags=re.IGNORECASE)


def _clausulas_validas(
    partes: list[str], com_interrogacao: bool
) -> list[str]:
    """Sanitizar cláusulas fatiadas: strip, min 4 chars, teto de 3."""
    saida: list[str] = []
    for parte in partes:
        p = parte.strip().rstrip("?").strip()
        if len(p) < 4:
            continue
        saida.append(p + "?" if com_interrogacao else p)
        if len(saida) == 3:
            break
    return saida