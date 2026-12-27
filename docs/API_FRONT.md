# API do chat de regras de Tormenta 20: guia para o front

Este documento é o contrato entre o site (https://a-tormenta.vercel.app) e a API do chat.
Os mesmos dados estão em formato OpenAPI em [`docs/openapi.json`](openapi.json). Com a API no ar, há uma página Swagger interativa em `https://<API>/docs`.

## Resumo em 30 segundos

- URL base: `https://<API_DOMINIO>`. O dono do back passa o domínio. Localmente, use `http://localhost:8010`.
- Todo pedido leva o cabeçalho `X-Sessao` com um uuid v4 que o front gera e guarda.
- O fluxo principal é uma rota só, `POST /perguntar`, que recebe o texto do jogador.
- A resposta sempre traz um campo `tipo`. O front decide o que desenhar a partir dele.
- Uma pergunta demora de 5 a 30 segundos. Mostre um indicador de "pensando…".
- O CORS só aceita `https://a-tormenta.vercel.app` e `http://localhost:3000`. Previews da Vercel ficam bloqueados; peça a liberação se precisar.

## Sessão: o cabeçalho `X-Sessao`

A API guarda a conversa (histórico, ficha do personagem, contexto) no servidor por 7 dias. O `X-Sessao` diz de qual conversa é o pedido.

```ts
function sessaoId(): string {
  let id = localStorage.getItem("t20-sessao");
  if (!id) {
    id = crypto.randomUUID();
    localStorage.setItem("t20-sessao", id);
  }
  return id;
}
```

- Sem o cabeçalho, a API responde `400`.
- Para começar uma conversa nova, chame `POST /novo`. Pode manter o mesmo id.
- O servidor não devolve o histórico. Se o front quiser mostrar mensagens antigas após recarregar a página, guarde-as no `localStorage` também.

## Rotas

| Método e rota | Corpo JSON | Para quê |
|---|---|---|
| `POST /perguntar` | `{ "texto": string, "tabela"?: string }` | Toda mensagem que o jogador digita |
| `POST /novo` | nenhum | Botão "nova conversa" |
| `POST /feedback` | `{ "valor": "errado" \| "parcial", "faltou"?: string }` | Botões de avaliação abaixo da última resposta |
| `GET /ficha` | nenhum | Mostra a ficha do personagem que o chat entendeu |
| `POST /ficha` | `{ "texto": "nivel=5 classe=Arcanista raca=Elfo itens=\"Adaga, Escudo\"" }` | Corrige a ficha |
| `POST /salvar` | `{ "texto"?: string }` | Arquiva a sessão de jogo com um relato opcional |
| `GET /saude` | nenhum | Checagem de que o servidor está no ar; não exige `X-Sessao` |

Limites de tamanho: `texto` e `faltou` aceitam até 2000 caracteres, e `texto` de `/perguntar` não pode ser vazio. Fora disso a API responde `422`.

## A resposta: o campo `tipo`

Toda rota devolve um objeto com `tipo`. Os outros campos só aparecem quando têm valor; campos nulos não vêm.

| `tipo` | Campos | O que o front faz |
|---|---|---|
| `resposta` | `resposta`, `ground`, `recomendacao`? | Mostra `resposta` como **markdown**. Mostra `ground` pequeno, abaixo. Se vier `recomendacao`, mostra antes da resposta. Habilita os botões de feedback. |
| `saudacao` | `resposta` | Mostra `resposta` como mensagem do chat. |
| `escolher_tabela` | `opcoes: [{ tabela, trechos }]` | A pergunta foi vaga. Mostra cada `tabela` como botão. No clique, reenvia **o mesmo texto** com `tabela` preenchida. |
| `feedback_registrado` | `valor` | O jogador escreveu uma avaliação ("deu certo") e ela foi registrada. Mostra um "obrigado" discreto. |
| `feedback_repetido` | nenhum | A última resposta já tinha sido avaliada. Pode ignorar. |
| `arquivado` | `resumo` | Sessão salva. Mostra uma confirmação e sugere "nova conversa". |
| `erro` | `mensagem` | Mostra `mensagem` como aviso no chat. Não é erro HTTP: o status é `200`. |
| `novo` | nenhum | Limpa as mensagens da tela. |
| `ficha` | `ficha`, `erros`? | Mostra `ficha` (texto com quebras de linha). A última linha cita o comando `/ficha` do terminal: pode ser escondida. Mostra `erros`, se houver. |

As citações dentro de `resposta` vêm no formato `[Magias > Tormenta20 - Jogo do Ano]`. Se quiser, destaque-as com uma regex.

### Exemplo: resposta normal

```json
{
  "tipo": "resposta",
  "resposta": "A magia **Bola de Fogo** ... [Magias > Tormenta20 - Jogo do Ano]",
  "ground": "ground: 100% (1/1 citações no contexto)"
}
```

### Exemplo: pergunta vaga e reenvio

```json
{ "tipo": "escolher_tabela",
  "opcoes": [ { "tabela": "Magias", "trechos": 7 }, { "tabela": "Poderes", "trechos": 3 } ] }
```

O jogador clica em "Magias", e o front envia:

```json
{ "texto": "como eu causo mais dano?", "tabela": "Magias" }
```

A escolha vale só para essa pergunta.

## Erros HTTP

| Status | Quando | O que fazer |
|---|---|---|
| `400` | Faltou o `X-Sessao` | Bug do front: sempre envie o cabeçalho. |
| `404` | Recurso desligado no servidor (feedback ou ficha) | Esconda o botão correspondente. |
| `422` | Corpo inválido | Valide antes de enviar: texto vazio ou longo demais. |
| `429` | Mais de 10 perguntas por minuto do mesmo IP | Mostre "espere um pouco". O cabeçalho `Retry-After` diz quantos segundos. |
| `5xx` ou falha de rede | Servidor fora ou reiniciando | Mostre "tente de novo" com um botão; não reenvie sozinho. |

Os erros HTTP vêm como `{ "detail": "mensagem" }`. No `422`, `detail` é uma lista.

## Tempo de resposta

- Uma pergunta leva de 5 a 30 segundos. O servidor responde um pedido por vez, então com vários usuários pode demorar mais.
- Use timeout de 120 segundos no `fetch`.
- Desabilite o botão de enviar enquanto espera. Dois envios seguidos viram duas perguntas na conversa.
- Não há streaming: a resposta chega inteira.

## Cliente pronto para colar (TypeScript)

```ts
const API = process.env.NEXT_PUBLIC_T20_API ?? "http://localhost:8010";

export type Turno = {
  tipo: "resposta" | "saudacao" | "escolher_tabela" | "feedback_registrado"
      | "feedback_repetido" | "arquivado" | "erro" | "novo" | "ficha";
  resposta?: string;
  ground?: string;
  recomendacao?: string;
  opcoes?: { tabela: string; trechos: number }[];
  mensagem?: string;
  valor?: string;
  resumo?: Record<string, unknown>;
  ficha?: string;
  erros?: string[];
};

export class ErroApi extends Error {
  constructor(public status: number, message: string, public retryAfter?: number) {
    super(message);
  }
}

async function chamar(caminho: string, metodo: "GET" | "POST", corpo?: unknown): Promise<Turno> {
  const r = await fetch(`${API}${caminho}`, {
    method: metodo,
    headers: { "Content-Type": "application/json", "X-Sessao": sessaoId() },
    body: corpo === undefined ? undefined : JSON.stringify(corpo),
    signal: AbortSignal.timeout(120_000),
  });
  if (!r.ok) {
    const dados = await r.json().catch(() => ({}));
    const msg = typeof dados.detail === "string" ? dados.detail : `Erro ${r.status}`;
    throw new ErroApi(r.status, msg, Number(r.headers.get("Retry-After")) || undefined);
  }
  return r.json();
}

export const t20 = {
  perguntar: (texto: string, tabela?: string) => chamar("/perguntar", "POST", { texto, tabela }),
  novo: () => chamar("/novo", "POST"),
  feedback: (valor: "errado" | "parcial", faltou?: string) =>
    chamar("/feedback", "POST", { valor, faltou }),
  verFicha: () => chamar("/ficha", "GET"),
  corrigirFicha: (texto: string) => chamar("/ficha", "POST", { texto }),
  salvar: (texto?: string) => chamar("/salvar", "POST", { texto: texto ?? "" }),
};
```

Coloque `NEXT_PUBLIC_T20_API=https://<API_DOMINIO>` nas variáveis de ambiente do projeto na Vercel.

## Testar com curl

```bash
API=http://localhost:8010
curl -s -X POST $API/perguntar \
  -H 'Content-Type: application/json' -H 'X-Sessao: teste-1' \
  -d '{"texto":"Qual a CD de Bola de Fogo?"}'

curl -s -X POST $API/perguntar \
  -H 'Content-Type: application/json' -H 'X-Sessao: teste-1' \
  -d '{"texto":"e quanto custa em PM?"}'   # a API lembra que o assunto é Bola de Fogo
```
