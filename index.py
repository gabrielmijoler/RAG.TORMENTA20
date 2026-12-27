import json
import os
import sys
import time
from collections import Counter

# Proteção de CPU (igual rag_core): numpy (via langchain_community) carrega
# ANTES do rag_core aqui — as variáveis precisam valer desde o primeiro import.
os.environ["OMP_NUM_THREADS"] = "2"
os.environ["MKL_NUM_THREADS"] = "2"
os.environ["OPENBLAS_NUM_THREADS"] = "2"

from langchain_community.callbacks.manager import get_openai_callback
from langchain_core.messages import AIMessage, HumanMessage

import rag_core
from historico import dividir_historico
from rag_core import (
    MODELOS_GRATUITOS,
    PROMPT_TRADUCAO,
    SYSTEM_PROMPT,
    RecusaTraducao,
    SaidaDegenerada,
    _e_degenerado,
    e_cota_esgotada,
    e_modelo_indisponivel,
    e_recusa,
    e_transitorio,
    eh_saudacao_pura,
    exigir_citacoes,
    linha_ground,
    precisa_de_historico,
    reformular_pergunta,
    trocar_modelo,
)

# Flags lidas do ambiente SEM importar rag_v2: no caminho padrão (v1) nenhum módulo
# da v2 é importado (tests/test_v1_inalterada.py confere sys.modules).
V2_LIGADO = os.environ.get("ARQUITETURA", "").strip().lower() == "v2"
SINAIS_LIGADO = os.environ.get("SINAIS", "").strip().lower() in ("1", "true", "sim", "on")
if V2_LIGADO:
    from rag_v2.dicionario import do_corpus
    from rag_v2.equivalencias import expandir, extrair
    from rag_v2.escopo import escolher, opcoes, priorizar
    from rag_v2.integracao import bloco_dicas, descrever, usar_v2
    from rag_v2.passos import CRITERIO_FISICO, montar_ficha
    from rag_v2.porcamada import resumos_por_camada
    from rag_v2.intencao import bloco_intencao
    from rag_v2.leitura import ler
    from rag_v2.recuperacao import indexar_registros, recuperar_v2
    from rag_v2.sessao import Sessao
    from rag_v2.sinonimos import dicas_de_tabela
if SINAIS_LIGADO:
    from rag_v2 import sinais
# Feedback em linguagem natural ("deu certo", "em partes"): sinal FRACO, só junto com
# SINAIS=1 (é preciso haver uma resposta registrada para avaliar).
FEEDBACK_NATURAL_LIGADO = SINAIS_LIGADO and os.environ.get(
    "FEEDBACK_NATURAL", "").strip().lower() in ("1", "true", "sim", "on")
if FEEDBACK_NATURAL_LIGADO:
    from rag_v2 import feedback as feedback_natural

# ==========================================
# 1. LLM + COLEÇÃO + RETRIEVER + CHAIN
# (chaves carregadas do .env pelo rag_core)
# ==========================================
llm = rag_core.criar_llm()
try:
    chunks = rag_core.montar_chunks()
except NotImplementedError as erro:
    print(erro)
    sys.exit(1)

# Cliente ÚNICO da sessão: o Qdrant embutido só admite um client aberto por
# path (lock exclusivo) e o mesmo client serve a busca e o arquivamento.
conexao = rag_core.escolher_conexao_qdrant()
client_qdrant = rag_core.QdrantClient(**conexao)
embeddings = rag_core.obter_embeddings()
retriever_comprimido = rag_core.montar_retriever(
    chunks, conexao=conexao, cliente=client_qdrant
)

# SYSTEM_PROMPT (com a regra anti-alucinação) entra intacto.
# com_historico=True só injeta as mensagens do diálogo entre system e human.
# Só a SÍNTESE: a busca acontece uma vez na etapa 3 com a pergunta reformulada,
# e a síntese recebe a ENTRADA REAL do usuário (formatos: 'liste em 3 colunas').
cadeia = rag_core.montar_cadeia_resposta(SYSTEM_PROMPT, llm, com_historico=True)

# v2 (ARQUITETURA=v2): analisador de pergunta sem LLM. Com v1 (padrão) nada
# disso é montado e o chat segue exatamente como antes.
BM25_K_V2 = 20   # candidatos lexicais por busca no caminho v2 (a v1 segue com 3)
if V2_LIGADO:
    print("Arquitetura v2: montando o dicionário de nomes do corpus...")
    dicionario_v2 = do_corpus()
    registros_v2 = indexar_registros(chunks)
    # Siglas que o próprio livro define (PM = pontos de mana, PV = pontos de vida): a busca
    # por vetor não as liga, então a pergunta é expandida nos dois sentidos.
    equivalencias_v2 = extrair(d.page_content for d in chunks)
    print(f"  equivalências do livro: {sorted(' = '.join(sorted(g)) for g in equivalencias_v2)}")
    # BM25 com k=3 só trazia 3 lexicais; com mais, quem escreve "recupera ... PM" literal entra.
    retriever_comprimido.base_retriever.retrievers[1].k = BM25_K_V2
    # Ficha (classe, raça, nível, itens) e foco (última entidade) da sessão v2.
    sessao = Sessao()
else:
    dicionario_v2, registros_v2, sessao, equivalencias_v2 = None, None, None, ()
# Última leitura e telemetria da recuperação v2 (mostradas pelo /entendi).
ultima_leitura = None
ultima_telemetria = None
# Último evento de sinal (SINAIS=1): alvo do /errado e do /parcial.
ultimo_evento = None
ultimo_avaliado = False   # a última resposta já recebeu feedback (comando ou conversa)?

# APENAS HumanMessage (pergunta bruta) e AIMessage (resposta final).
# Nunca o texto do {context} — o contexto é descartado a cada rodada.
chat_history = []

# O LLM recebe a conversa inteira; só este teto de caracteres (~6 mil tokens) corta o mais antigo.
HISTORICO_MAX_CHARS = int(os.environ.get("HISTORICO_MAX_CHARS", "24000"))


# Resumo das mensagens que passaram do teto; `resumidas` = quantas já entraram nele.
resumo_antigo = ""
resumidas = 0

PROMPT_RESUMO = (
    "Atualize o resumo desta conversa sobre regras de Tormenta 20 com as mensagens novas. "
    "Em português, até 8 linhas: personagem, regras e nomes discutidos, o que o jogador "
    "decidiu ou ainda quer saber. Só o que foi dito; não invente números nem regras.\n\n"
    "Resumo atual:\n{resumo}\n\nMensagens novas:\n{mensagens}\n\nResumo atualizado:"
)


def _atualizar_resumo(antigas: list) -> None:
    global resumo_antigo, resumidas
    novas = antigas[resumidas:]
    texto = "\n".join(
        f"{'Jogador' if isinstance(m, HumanMessage) else 'Mestre'}: {m.content}" for m in novas)
    resumo = com_fallback(
        lambda: llm.invoke(PROMPT_RESUMO.format(resumo=resumo_antigo or "(vazio)",
                                                mensagens=texto)).content.strip(),
        "resumo da conversa")
    if resumo:  # falhou: mantém o resumo anterior e tenta de novo no próximo turno
        resumo_antigo, resumidas = resumo, len(antigas)


def historico_recente() -> list:
    antigas, mantidas = dividir_historico(chat_history, HISTORICO_MAX_CHARS)
    if len(antigas) > resumidas:
        print(f"    histórico acima do teto: resumindo {len(antigas) - resumidas} mensagens antigas")
        _atualizar_resumo(antigas)
    if not resumo_antigo:
        return mantidas
    return [HumanMessage(f"[Resumo da conversa anterior] {resumo_antigo}"),
            AIMessage("Entendido."), *mantidas]

# Filtro por metadados ativo (/filtro tabela=Magias ...) — vale até /filtro
# limpar ou /novo; None/vazio = busca ampla (mesmo comportamento do A/B).
filtros_ativos: dict = {}
# True enquanto a tabela escolhida numa pergunta sem escopo vale só para ela.
filtro_do_escopo = False



# -----------------------------------------
# Detector de fim de sessão (gatilho da
# memória de longo prazo)
# -----------------------------------------
PALAVRAS_SUCESSO = ["sessão encerrada", "fim de sessão", "sessão terminou",
                    "derrotamos", "vencemos o boss", "campanha avançou",
                    "excelente sessão", "funcionou"]


def eh_relato_sucesso(texto: str) -> bool:
    """True para relatos de fim/resultado de sessão com corpo suficiente."""
    t = texto.lower()
    return any(p in t for p in PALAVRAS_SUCESSO) and len(t.split()) > 3

COMANDOS = ("/filtro tabela=X [fonte=Y tipo=Z]  restringe a busca por metadados ("
            "'/filtro' lista valores, 'limpar' desliga)  |  "
            "/salvar  arquiva a sessão atual (relato opcional)  |  "
            "/novo  limpa o histórico e começa outra sessão  |  "
            + ("/entendi  mostra como a última pergunta foi lida (v2)  |  "
               "/ficha [campo=valor]  mostra/corrige ficha e foco (v2)  |  "
               if V2_LIGADO else "")
            + ("/errado, /parcial  avaliam a última resposta (SINAIS=1)  |  "
               if SINAIS_LIGADO else "")
            + "/sair  encerra")
BANNER = """
==============================================================================
  RAG de Tormenta 20 — chat contínuo com memória de sessão
==============================================================================
  Digite sua pergunta de regra.
  Comandos: """ + COMANDOS + "\n" + "=" * 78


def com_fallback(rodar, descricao):
    """Tenta os modelos gratuitos em ordem. Devolve None se todos falharem."""
    for modelo in MODELOS_GRATUITOS:
        trocar_modelo(llm, modelo)
        for _ in range(2):
            try:
                saida = rodar()
                print(f"    [modelo: {modelo}] ({descricao})")
                return saida
            except Exception as e:
                if e_cota_esgotada(e):
                    print(f"    [{modelo}] cota/chave esgotada, próximo modelo...")
                    break
                elif e_transitorio(e):
                    print(f"    [{modelo}] sobrecarregado ({str(e)[:80]}), "
                          f"aguardando 5s...")
                    time.sleep(5)
                elif e_modelo_indisponivel(e):
                    print(f"    [{modelo}] indisponível, próximo modelo...")
                    break
                elif isinstance(e, RecusaTraducao):
                    print(f"    [{modelo}] recusou a reformulação, próximo modelo...")
                    break
                elif isinstance(e, SaidaDegenerada):
                    # degeneração é não-determinística: 1 retry no MESMO
                    # modelo (2ª tentativa do loop) e depois o próximo.
                    print(f"    [{modelo}] saída degenerada, nova tentativa...")
                else:
                    raise
    print(f"    todos os modelos falharam em: {descricao}")
    return None


def traduzir_para_t20(consulta: str) -> str:
    """Converte a dúvida em pergunta técnica (PROMPT_TRADUCAO do rag_core).

    Nunca derruba a sessão e nunca devolve string de recusa: se todos os
    modelos recusarem (ou a tentativa esgotar), a busca recebe a pergunta
    CRUA original — melhor query ruim do que query bloqueio de segurança.
    """
    cadeia = PROMPT_TRADUCAO | llm

    def _traduzir():
        texto = cadeia.invoke({"queixa": consulta}).content.strip()
        if e_recusa(texto):
            raise RecusaTraducao(f"bloqueio de segurança: {texto[:60]}")
        # só ortografia: a saída é a própria frase (pode não ter '?'); o que não pode é
        # preâmbulo ou várias linhas
        if not texto or "\n" in texto or len(texto) > 300:
            raise RecusaTraducao(f"saída inválida: {texto[:60]}")
        if _e_degenerado(texto):
            # 'Quellsellsellsells deep overtells…?' — pergunta com formato
            # válido mas com repetição quebrada: o com_fallback tenta o
            # próximo modelo em vez de buscar com a query envenenada.
            raise RecusaTraducao(f"saída degenerada: {texto[:60]}")
        return texto

    # com_fallback ja engole RecusaTraducao (proximo modelo); se todos
    # recusarem/falharem ele devolve None e o contrato abaixo usa a pergunta crua.
    traducao = com_fallback(_traduzir, "reformulação")
    if not traducao or e_recusa(traducao):
        print(f"    -> sem reformulação válida, buscando com: {consulta[:70]}")
        return consulta
    return traducao


def buscar(pergunta_t20: str, pergunta_real: str | None = None):
    """Candidatos (reformulada + real), rerank com a query real, 1 chunk/reg."""
    docs = rag_core.recuperar(
        retriever_comprimido, pergunta_t20, pergunta_real, filtros=filtros_ativos,
        decompor=rag_core.modo_estrategia() == "decompor",
    )
    if filtros_ativos:
        ativo = " ".join(f"{k}={v}" for k, v in filtros_ativos.items())
        print(f"    filtro: {ativo} -> {len(docs)} docs no top final")
    for i, doc in enumerate(docs, 1):
        score = doc.metadata.get("relevance_score", 0)
        fonte = doc.metadata.get("Fonte") or doc.metadata.get("Tabela") or "Geral"
        print(f"    {i:>2}. {score:.3f}  [{str(fonte)[:44]}]")
    return docs


def mostrar_docs_v2(docs) -> None:
    """Lista os documentos do caminho v2 (a buscar() da v1 não foi alterada)."""
    for i, doc in enumerate(docs, 1):
        score = doc.metadata.get("relevance_score", 0)
        fonte = doc.metadata.get("Fonte") or doc.metadata.get("Tabela") or "Geral"
        print(f"    {i:>2}. {score:.3f}  [{str(fonte)[:44]}]")


def resumir_camada(pedido: str, docs) -> str:
    """Chamada curta do map-reduce: um lote de uma tabela, sem histórico."""
    return com_fallback(
        lambda: cadeia.invoke({"input": pedido, "context": docs, "chat_history": []}),
        "resumo da camada")


def gerar_resposta(entrada: str, docs):
    """Sintetiza a partir dos docs já recuperados, respondendo à entrada REAL.

    `entrada` (o que o usuário digitou) vai para {input} — é ela que carrega
    pedidos de formato ("liste em 3 colunas"); `docs` veio da etapa 3, buscada
    com a pergunta reformulada. Nunca mais de uma busca por pergunta.

    Guard da Regra 2 (exigir_citacoes): se a resposta sair sem nenhuma
    citação [...], re-invoca UMA vez com AVISO_CITACAO carimbado — recusa
    sem fonte também aciona. Com o contexto dos docs, uma citação FORA do
    contexto também re-invoca (aviso_reparo com as fontes inválidas e as
    válidas). Máx. 2 chamadas por tentativa de modelo.
    """
    def gerar(texto: str) -> str:
        with get_openai_callback() as cb:
            saida = cadeia.invoke({
                "input": texto,
                "context": docs,
                "chat_history": historico_recente(),
            })
        print(
            f"    tokens: {cb.total_tokens} "
            f"(prompt {cb.prompt_tokens} / resposta {cb.completion_tokens})"
        )
        return saida

    def rodar():
        contexto = "\n".join(getattr(d, "page_content", str(d)) for d in docs)
        saida = exigir_citacoes(gerar, entrada, contexto=contexto)
        if _e_degenerado(saida):
            # loop de lista (ex.: 49x 'T$ X [Alquímicos > …]') — nunca
            # imprimir nem anexar ao histórico; o com_fallback tenta de novo.
            raise SaidaDegenerada(f"saída degenerada: {saida[:60]!r}")
        return saida

    return com_fallback(rodar, "resposta final")


def tratar_filtro(arg: str) -> None:
    """Aplica, lista ou limpa o filtro de metadados (/filtro ...)."""
    if not arg:
        if filtros_ativos:
            ativo = " ".join(f"{k}={v}" for k, v in filtros_ativos.items())
            print(f"Filtro ativo: {ativo}")
        else:
            print("Sem filtro — busca ampla.")
        for chave in rag_core.CHAVES_FILTRO:
            valores = Counter(
                str(d.metadata.get(chave)) for d in chunks if d.metadata.get(chave)
            )
            top = ", ".join(f"{v}({n})" for v, n in valores.most_common(8))
            print(f"  {chave}: {top}")
        print('Uso: /filtro tabela=Magias  |  /filtro fonte="Tormenta20 - Jogo do Ano"'
              "  |  /filtro tipo=Arcana  |  /filtro limpar")
        return

    if arg.lower() in ("limpar", "off", "desligar"):
        filtros_ativos.clear()
        print("Filtro removido — busca ampla.")
        return

    novos = rag_core.parsear_filtros(arg)
    if not novos:
        print(f"Não entendi: {arg!r}")
        print('Uso: /filtro tabela=Magias  |  /filtro fonte="Tormenta20 - Jogo do Ano"'
              "  |  /filtro tipo=Arcana  |  /filtro limpar")
        return
    filtros_ativos.clear()
    filtros_ativos.update(novos)
    ativo = " ".join(f"{k}={v}" for k, v in filtros_ativos.items())
    print(f"Filtro aplicado: {ativo}")
    print("Vale para as próximas perguntas até /filtro limpar ou /novo.")


def opcoes_de_escopo(entrada: str) -> list:
    """[(tabela, n_trechos)] dos candidatos da pergunta sem nome (sem LLM)."""
    print(f"Entrada sem escopo, oferecendo opções de tabela...{entrada}")
    return priorizar(opcoes(retriever_comprimido.base_retriever.invoke(entrada)),
                     dicas_de_tabela(entrada))


def escolher_escopo(entrada: str) -> str | None:
    """Pergunta sem nome: oferece as tabelas dos candidatos (sem LLM) e devolve a escolha."""
    opcoes_ = opcoes_de_escopo(entrada)
    if not opcoes_:
        return None
    print("\n  Não achei um nome nem uma categoria na sua pergunta. Em qual área procurar?")
    for i, (tabela, n) in enumerate(opcoes_, 1):
        print(f"    {i}. {tabela}  — {n} trechos")
    while True:
        try:
            resposta = input("  número ou nome da tabela (Enter = responder assim mesmo): ")
        except (EOFError, KeyboardInterrupt):
            return None
        if not resposta.strip():
            return None
        tabela = escolher(resposta, opcoes_)
        if tabela:
            return tabela
        print(f"  '{resposta.strip()}' não é uma das opções acima. Digite o número ou o nome exato.")


def processar(entrada: str, tabela: str | None = None, interativo: bool = True) -> dict:
    """Roda um turno e devolve o resultado para a API (o CLI só usa os prints).

    `tabela`: escolha do front para uma pergunta sem escopo; vale só para este turno.
    `interativo=False`: nunca chama input(); pergunta sem escopo devolve `escolher_tabela`.
    """
    global filtro_do_escopo
    if tabela and not filtros_ativos:
        filtros_ativos["Tabela"] = tabela
        filtro_do_escopo = True
    try:
        return _processar(entrada, interativo)
    finally:
        if filtro_do_escopo:   # a escolha de escopo vale só para esta pergunta
            filtros_ativos.clear()
            filtro_do_escopo = False


def _processar(entrada: str, interativo: bool) -> dict:
    global ultima_leitura, ultima_telemetria, ultimo_evento, ultimo_avaliado
    # Feedback em linguagem natural sobre a resposta anterior. Reconhecido: vira sinal
    # fraco e a mensagem NÃO vai ao RAG nem ao histórico. Não reconhecido: segue normal.
    if FEEDBACK_NATURAL_LIGADO and ultimo_evento is not None:
        lido = feedback_natural.interpretar(entrada)
        if lido is not None:
            if ultimo_avaliado:
                print("\n  (essa resposta já foi avaliada — feedback não registrado de novo)")
                return {"tipo": "feedback_repetido"}
            if sinais.registrar(sinais.feedback(
                    ultimo_evento, lido.valor, lido.faltou, forca="fraco",
                    confianca=lido.confianca, texto=lido.texto)):
                ultimo_avaliado = True
                print(f"\n  (feedback entendido: {lido.valor}, confiança {lido.confianca} — "
                      "registrado como sinal fraco)")
            return {"tipo": "feedback_registrado", "valor": lido.valor}
    # Saudação pura: resposta fixa, sem LLM, sem busca e SEM gravar no
    # chat_history — a janela de memória fica só com o que é de regra.
    if eh_saudacao_pura(entrada):
        print("\n  saudação detectada — RAG não chamado (0 tokens)")
        saudacao = ("Olá! Sou o arquivista de Tormenta 20. Posso responder perguntas "
                    "sobre regras, raças, classes, magias e bestas descritas na "
                    "base. Como posso ajudar?")
        print("\n" + "=" * 78)
        print(saudacao)
        print("=" * 78)
        return {"tipo": "saudacao", "resposta": saudacao}

    # Relato de fim de sessão: arquiva a sessão e sai SEM rodar o RAG e SEM
    # gravar no chat_history (janela de memória só com perguntas de regra).
    if eh_relato_sucesso(entrada):
        print("\n  [ok] fim de sessão detectado — arquivando resumo...")
        return arquivar_sessao(relato_com_ficha(entrada) if V2_LIGADO else entrada, "auto")

    # v2: leitura sem LLM (com ficha e foco da sessão). Com /filtro ativo a
    # v1 assume (o filtro é dela).
    tempos: dict = {}
    t0 = time.perf_counter()
    leitura = ler(entrada, dicionario_v2, sessao) if dicionario_v2 is not None else None
    tempos["leitura"] = time.perf_counter() - t0
    global filtro_do_escopo
    if leitura is not None and leitura.tipo == "sem_nome" and not filtros_ativos:
        if interativo:
            tabela = escolher_escopo(entrada)
        else:
            opcoes_ = opcoes_de_escopo(entrada)
            if opcoes_:   # o front mostra as opções e reenvia a pergunta com `tabela`
                return {"tipo": "escolher_tabela",
                        "opcoes": [{"tabela": t, "trechos": n} for t, n in opcoes_]}
            tabela = None
        if tabela:
            filtros_ativos["Tabela"] = tabela   # com filtro, a v1 assume (ver abaixo)
            filtro_do_escopo = True
    v2 = leitura is not None and usar_v2(leitura) and not filtros_ativos
    ultima_leitura, ultima_telemetria = leitura, None
    if leitura is not None:
        print(f"\n  [v2] tipo={leitura.tipo} confiança={leitura.confianca} "
              f"k={leitura.k} -> {'v2' if v2 else 'v1 (fallback)'}  (/entendi detalha)")
        if leitura.texto_resolvido:
            print(f"    foco da sessão: {leitura.texto_resolvido}")

    print("\n  [1/4] reformulando com o histórico")
    t0 = time.perf_counter()
    janela = historico_recente()
    print(f"    janela de memória: {len(janela)}/{len(chat_history)} mensagens")
    if v2:
        # opção C: confiança média/alta dispensa a reformulação por LLM; a
        # referência ("e a CD dela?") já foi resolvida pelo foco da sessão
        reescrita = leitura.texto_resolvido or entrada
        print("    -> v2: reformulação pulada")
    elif not janela:
        reescrita = entrada
        print("    -> sem histórico, pergunta mantida")
    elif not precisa_de_historico(entrada):
        # sem anáfora a reescrita não agrega — e já devolveu card de resposta
        # fabricado (T$ 100 [Alquímicos > …]) que envenenou a busca do turno
        # seguinte; pular o LLM aqui é ao mesmo tempo barato e seguro.
        reescrita = entrada
        print("    -> sem anáfora, pergunta mantida")
    else:
        reescrita = reformular_pergunta(entrada, janela, llm)
        if reescrita != entrada:
            print(f"    -> {reescrita}")
        else:
            print("    -> reformulação inválida, pergunta original mantida")

    tempos["reformulacao"] = time.perf_counter() - t0

    print("  [2/4] traduzindo para termos do sistema")
    t0 = time.perf_counter()
    if v2 and leitura.usar_llm == "nenhum":
        pergunta_t20 = reescrita
        print("    -> v2: tradução pulada (confiança alta)")
    else:
        pergunta_t20 = traduzir_para_t20(reescrita)
        print(f"    -> {pergunta_t20}")
    if equivalencias_v2:
        expandida = expandir(pergunta_t20, equivalencias_v2)
        if expandida != pergunta_t20:
            pergunta_t20 = expandida
            print(f"    -> + equivalências: {pergunta_t20}")

    tempos["traducao"] = time.perf_counter() - t0

    print("  [3/4] recuperando (BM25 + denso + reranker)")
    t0 = time.perf_counter()
    if v2:
        docs, ultima_telemetria = recuperar_v2(
            retriever_comprimido, leitura, registros_v2, pergunta_t20, reescrita)
        print(f"    v2: {ultima_telemetria['candidatos']} candidatos, "
              f"{ultima_telemetria['garantidos']} vagas garantidas")
        mostrar_docs_v2(docs)
    else:
        docs = buscar(pergunta_t20, reescrita)

    tempos["recuperacao"] = time.perf_counter() - t0

    print("  [4/4] gerando resposta")
    t0 = time.perf_counter()
    # a lista de verificação vai só para a síntese; o histórico guarda a entrada real
    if v2 and leitura.recomendacao:
        print("\n" + leitura.recomendacao)
    # v2 só: o que o jogador quer e as partes do pedido (a v1 segue com a entrada crua)
    if v2 and leitura.objetivo:
        # 20+ trechos não cabem no LLM: um resumo por camada, e a ficha é montada pelo código
        resumos = resumos_por_camada(docs, entrada, resumir_camada, CRITERIO_FISICO)
        print(f"    map: {len(docs)} trechos -> {len(resumos)} camadas com resumo")
        resposta = montar_ficha(leitura.escolhas, resumos)
    else:
        resposta = gerar_resposta(entrada + ((bloco_dicas(leitura) + bloco_intencao(entrada)) if v2 else ""), docs)
    tempos["geracao"] = time.perf_counter() - t0
    if resposta is None:
        mensagem = "Não consegui gerar uma resposta estável agora — tente reformular a pergunta."
        print("\n" + mensagem)
        return {"tipo": "erro", "mensagem": mensagem}

    ground = linha_ground(resposta, docs)
    print("\n" + "=" * 78)
    print(resposta)
    print(ground)
    print("=" * 78)

    chat_history.append(HumanMessage(entrada))
    chat_history.append(AIMessage(resposta))
    if leitura is not None:
        sessao.atualizar(leitura)
    if SINAIS_LIGADO:
        ultimo_evento = sinais.montar_evento(
            leitura, docs, resposta, tempos, ultima_telemetria,
            "v2" if V2_LIGADO else "v1", pergunta=entrada)
        sinais.registrar(ultimo_evento)
        ultimo_avaliado = False
    return {"tipo": "resposta", "resposta": resposta, "ground": ground,
            "recomendacao": leitura.recomendacao if v2 else None}


def arquivar_sessao(relato: str, origem: str) -> dict:
    """Arquiva a conversa na memória longa (sessoes_campanha) do Qdrant."""
    if len(chat_history) < 2:
        print("    sem sessão em andamento no histórico — nada para arquivar.")
        return {"tipo": "erro", "mensagem": "Sem sessão em andamento para arquivar."}
    resumo = rag_core.salvar_sessao_campanha(
        chat_history, relato, llm, embeddings, client_qdrant, origem=origem)
    if resumo is None:
        print("    ⚠️  sessão NÃO arquivada (falha na extração do resumo).")
        return {"tipo": "erro", "mensagem": "Sessão não arquivada (falha na extração do resumo)."}
    print("\n" + "=" * 78)
    print(f"Resumo arquivado: {json.dumps(resumo, ensure_ascii=False)}")
    print("Sessão salva na memória de longo prazo (sessoes_campanha).")
    print("Digite /novo para iniciar uma nova sessão.")
    print("=" * 78)
    return {"tipo": "arquivado", "resumo": resumo}


def nova_sessao() -> None:
    """Zera a conversa (/novo no CLI, POST /novo na API)."""
    global resumo_antigo, resumidas, ultimo_evento, ultimo_avaliado
    chat_history.clear()
    resumo_antigo, resumidas = "", 0
    filtros_ativos.clear()
    ultimo_evento, ultimo_avaliado = None, False
    if sessao is not None:
        sessao.zerar()


def exportar_estado() -> dict:
    """Estado da conversa que a API grava por sessão (no Redis)."""
    return {"chat_history": list(chat_history), "filtros_ativos": dict(filtros_ativos),
            "sessao": sessao, "resumo_antigo": resumo_antigo, "resumidas": resumidas,
            "ultimo_evento": ultimo_evento, "ultimo_avaliado": ultimo_avaliado}


def importar_estado(estado: dict | None) -> None:
    """Troca o estado global pelo da sessão; None = conversa nova."""
    global sessao, resumo_antigo, resumidas, ultimo_evento, ultimo_avaliado
    if estado is None:
        nova_sessao()
        return
    chat_history[:] = estado["chat_history"]   # in place: outros módulos guardam a lista
    filtros_ativos.clear()
    filtros_ativos.update(estado["filtros_ativos"])
    sessao = estado["sessao"]
    resumo_antigo, resumidas = estado["resumo_antigo"], estado["resumidas"]
    ultimo_evento, ultimo_avaliado = estado["ultimo_evento"], estado["ultimo_avaliado"]


def relato_com_ficha(relato: str) -> str:
    """A ficha da v2 vai junto do relato da memória longa (formato do resumo intacto)."""
    if sessao.ficha.vazia():
        return relato
    return f"{relato}\nFicha do personagem na sessão: {sessao.ficha.resumo()}."


def tratar_feedback(valor: str, faltou: str | None = None, interativo: bool = True) -> dict:
    """/errado e /parcial: sinal FORTE sobre a última resposta (só com SINAIS=1)."""
    global ultimo_avaliado
    if ultimo_evento is None:
        print("Nenhuma resposta para avaliar ainda.")
        return {"tipo": "erro", "mensagem": "Nenhuma resposta para avaliar ainda."}
    if interativo:
        pergunta = "  por que está errado (o que faltou ou o que está errado)? " \
            if valor == "errado" else "  o que faltou? "
        try:
            faltou = input(pergunta).strip() or None
        except (EOFError, KeyboardInterrupt):
            faltou = None
    if not sinais.registrar(sinais.feedback(ultimo_evento, valor, faltou)):
        return {"tipo": "erro", "mensagem": "Feedback não registrado."}
    ultimo_avaliado = True
    print(f"Obrigado — marcado como {valor}.")
    return {"tipo": "feedback_registrado", "valor": valor}


def main() -> None:
    print(BANNER)
    while True:
        try:
            entrada = input("\nvocê> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nEncerrando. Até logo!")
            break

        if not entrada:
            continue

        cmd = entrada.lower()
        if cmd == "/sair":
            print("Encerrando a sessão. Até logo!")
            break
        if cmd == "/novo":
            nova_sessao()
            print("Histórico limpo — nova sessão de RPG.")
            continue
        if V2_LIGADO and (cmd == "/ficha" or cmd.startswith("/ficha ")):
            argumentos = entrada[len("/ficha"):].strip()
            for erro in sessao.corrigir(argumentos) if argumentos else []:
                print(f"  ⚠️  {erro}")
            print(sessao.descrever())
            continue
        if SINAIS_LIGADO and cmd in ("/errado", "/parcial"):
            tratar_feedback(cmd[1:])
            continue
        if V2_LIGADO and cmd == "/entendi":
            print(descrever(ultima_leitura, ultima_telemetria))
            continue
        if cmd == "/filtro" or cmd.startswith("/filtro "):
            tratar_filtro(entrada[len("/filtro"):].strip())
            continue
        if cmd == "/salvar" or cmd.startswith("/salvar "):
            # Fallback manual do arquivamento: usa o histórico atual e o resto
            # da linha como relato (ou o padrão, se vier só o comando).
            relato = entrada[len("/salvar"):].strip() \
                or "Sessão arquivada manualmente pelo mestre."
            print("\n  arquivando sessão sob comando manual...")
            arquivar_sessao(relato_com_ficha(relato) if V2_LIGADO else relato, "manual")
            continue
        if entrada.startswith("/"):
            print(f"Comando desconhecido: {entrada}\n  {COMANDOS}")
            continue

        processar(entrada)


if __name__ == "__main__":
    main()
