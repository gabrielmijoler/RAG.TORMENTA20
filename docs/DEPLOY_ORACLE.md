# Deploy no Free Tier da Oracle Cloud

Sobe Qdrant, Redis, API e Caddy numa VM. O Caddy pega o certificado HTTPS sozinho; sem HTTPS, o site da Vercel não consegue chamar a API.

## 1. Criar a VM

- Shape `VM.Standard.A1.Flex` (ARM, Always Free): 2 a 4 OCPUs e 12 a 24 GB de RAM. O modelo de embedding e o reranker precisam de uns 4 GB.
- Imagem Ubuntu 24.04. Disco de boot de 100 GB.
- Anote o IP público.

## 2. Abrir as portas 80 e 443

A Oracle bloqueia em dois lugares, e os dois precisam ser abertos.

1. No console: VCN da VM, Security List, adicionar duas Ingress Rules: origem `0.0.0.0/0`, TCP, portas `80` e `443`.
2. Na VM, porque a imagem Ubuntu da Oracle traz um `iptables` que rejeita tudo:

```bash
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 80 -j ACCEPT
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 443 -j ACCEPT
sudo netfilter-persistent save
```

Não abra 6333, 6379 nem 8000. Elas ficam só na rede interna do Docker.

## 3. Instalar o Docker

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER   # sair e entrar de novo na sessão SSH
```

## 4. Copiar os arquivos

A API espera o corpus do aTormenta como pasta irmã. Copie também o `qdrant_storage` para não reindexar os 12.927 pontos. Pare o Qdrant local antes, para a cópia sair consistente.

```bash
# na sua máquina
make qdrant-down
rsync -a --exclude .venv --exclude .pip-tmp --exclude __pycache__ \
  ~/Documentos/RAG-Tormenta20 ubuntu@<IP>:~/
rsync -a ~/Documentos/aTormenta/data ubuntu@<IP>:~/aTormenta/
```

O `.env` vai junto no `rsync`. Confira que ele tem as chaves de LLM.

## 5. Configurar o domínio e a origem

No `.env` da VM, acrescente:

```bash
API_DOMINIO=<IP-com-traços>.sslip.io      # ex.: 129-146-10-20.sslip.io, ou um domínio seu
FRONT_ORIGEM=https://a-tormenta.vercel.app
LIMITE_POR_MIN=10
```

O `sslip.io` resolve qualquer `<ip>.sslip.io` para o próprio IP, e o Let's Encrypt aceita. Com domínio próprio, crie um registro A apontando para o IP e use esse nome.

## 6. Subir

```bash
cd ~/RAG-Tormenta20
make prod-up        # = docker compose -f compose.yaml -f compose.prod.yaml up -d --build
docker compose ps   # os quatro serviços devem ficar "healthy" ou "running"
```

O primeiro build leva de 10 a 20 minutos na VM ARM. A API demora uns 2 minutos para abrir, porque monta o corpus e carrega os modelos.

## 7. Conferir

```bash
curl https://<API_DOMINIO>/saude                 # {"ok":true}
curl -i -X OPTIONS https://<API_DOMINIO>/perguntar \
  -H 'Origin: https://a-tormenta.vercel.app' \
  -H 'Access-Control-Request-Method: POST' \
  -H 'Access-Control-Request-Headers: content-type,x-sessao'   # deve trazer access-control-allow-origin
```

Passe `https://<API_DOMINIO>` ao dev do front. Ele configura `NEXT_PUBLIC_T20_API` na Vercel.

## Atualizar depois

```bash
rsync ... (passo 4, sem o qdrant_storage)
make prod-up
```

## Limites conhecidos

- A API não tem login. O CORS barra outros sites, mas qualquer script pode chamá-la. O limite por IP (`LIMITE_POR_MIN`) protege as cotas de LLM contra abuso simples.
- Responde uma pergunta por vez. Com fila, o tempo de espera cresce.
- Logs: `docker logs -f api-t20`.
