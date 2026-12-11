# TrendsIA-P0: diff-analyzer

CLI que envia um diff (arquivo `.diff` ou repositório git) para um LLM compatível com a API da OpenAI e imprime um resumo da mudança, os arquivos alterados, possíveis problemas e sugestões.

- **Problema:** entender um diff com vários arquivos e é fácil perder problemas ou o propósito da mudança.
- **Público:** desenvolvedores que revisam código ou precisam entender o que um commit fez.
- **Por que um LLM:** Um LLM resume o diff e aponta riscos, e o prompt define o formato da resposta.

## Instalação

Requisitos:

- [uv](https://docs.astral.sh/uv/getting-started/installation/) 0.11.17 ou superior (< 0.12).
- Um endpoint de LLM compatível com a API da OpenAI.
- git 2.26 ou superior, somente para analisar repositórios.
- [gitleaks](https://github.com/gitleaks/gitleaks#installing) 8.19 ou superior, só para `scripts/validate.sh`.

```bash
git clone https://github.com/PauloFRC/TrendsIA-P0.git
cd TrendsIA-P0
uv sync --frozen        # instala as versões exatas de uv.lock
cp .env.example .env    # preencha LLM_MODEL e LLM_API_KEY
uv run --frozen diff-analyzer examples/exemplo.diff
```

## Configuração

A CLI lê somente o `.env` do diretório atual. Uma chave vazia usa o padrão e uma chave desconhecida dá erro.

| Chave | Padrão | Efeito |
| ----- | ------ | ------ |
| `LLM_BASE_URL` | `https://api.openai.com/v1` | URL http ou https do endpoint |
| `LLM_MODEL` | obrigatória | Nome exato do modelo no endpoint |
| `LLM_AUTH` | `required` | `required` envia `LLM_API_KEY`, que não pode ficar vazia |
| `LLM_API_KEY` | vazia | Chave de API |
| `LLM_TIMEOUT_CONNECT` | `5` | Segundos para conectar ao endpoint |
| `LLM_TIMEOUT_READ` | `120` | Segundos de espera pela resposta |
| `LLM_TLS_VERIFY` | `true` | `false` desliga a verificação do certificado TLS e mostra um aviso |
| `LLM_TEMPERATURE` | `0` | Temperatura, de 0 a 2 |
| `LLM_SEED` | `42` | Semente enviada ao modelo |
| `LLM_MAX_OUTPUT_TOKENS` | `1024` | Limite de tokens da resposta |
| `LLM_DATA_EGRESS` | `external` | **Ainda sem efeito.** |

- Endpoint sem credencial: `LLM_AUTH=none` e `LLM_API_KEY` vazia.
- A chave fica somente no `.env`. Nunca a coloque em `.env.example`, no código ou em um commit.

## Execução

```bash
uv run --frozen diff-analyzer examples/exemplo.diff           # arquivo .diff
uv run --frozen diff-analyzer .                               # mudanças não commitadas (git diff HEAD)
uv run --frozen diff-analyzer . --staged                      # só as mudanças preparadas
uv run --frozen diff-analyzer . --commit HEAD                 # um commit
uv run --frozen diff-analyzer . --range HEAD~3..HEAD          # intervalo de commits
uv run --frozen diff-analyzer /caminho/do/repo --commit HEAD  # outro repositório
uv run --frozen diff-analyzer . --commit HEAD > analise.md    # salva a análise
```

- O prompt padrão está em `src/diff_analyzer/prompts/default.md`. Para uma execução, troque-o por `-p "texto"` ou `--prompt-file arquivo.md`.
- `--verbose` acrescenta logs de depuração e o traceback dos erros.
- `--help` lista todas as opções.

## Erros

Cada erro sai no stderr como `Erro: <mensagem>`.

| Código | Situação | O que fazer |
| ------ | -------- | ----------- |
| 1 | Erro inesperado | Rode de novo com `--verbose` |
| 2 | Argumento ausente, desconhecido ou combinação inválida | Veja `--help` |
| 3 | Arquivo inexistente, diff vazio ou fora do formato, referência git inválida, prompt vazio | Corrija a entrada citada |
| 4 | `.env` ausente ou inválido, `LLM_API_KEY` vazia, git ausente | `cp .env.example .env`, corrija a chave citada, instale o git |
| 5 | Credencial recusada (HTTP 401/403) | Confira `LLM_API_KEY`, ou use `LLM_AUTH=required` |
| 6 | Endpoint inacessível ou tempo esgotado | Confira `LLM_BASE_URL` e o servidor, ou aumente os timeouts |
| 7 | Modelo inexistente, contexto insuficiente, 429/5xx, resposta vazia | Confira `LLM_MODEL`, use um diff menor ou tente mais tarde |
| 130 | Interrompido com Ctrl+C | - |

## Exemplo de entrada e saída

Entrada (`examples/exemplo.diff`):

```diff
diff --git a/app/sales.py b/app/sales.py
index 3b18e51..9c2d4f7 100644
--- a/app/sales.py
+++ b/app/sales.py
@@ -1,6 +1,13 @@
 """Simple statistics over the day's sales."""
 
 
 def total(sales):
     return sum(sale["amount"] for sale in sales)
 
+
+def average(sales):
+    return total(sales) / len(sales)
+
+
+def apply_discount(amount, percent):
+    return amount - amount * percent
```

Saída real, gerada com o modelo `qwen2.5-coder:7b` em um servidor local:

```text
1. **Resumo**: A mudança adiciona duas novas funções ao arquivo `sales.py`: `average` para calcular a média dos valores de vendas e `apply_discount` para aplicar um desconto a um valor.

2. **Arquivos alterados**:
   - `app/sales.py`: Este arquivo foi modificado para incluir as duas novas funções.

3. **Possíveis problemas**: 
   - Nenhum problema identificado.

4. **Sugestões**:
   - Adicionar um tratamento de caso onde a lista de vendas está vazia no cálculo da média (`average`), para evitar uma divisão por zero.
   - Considerar adicionar um tipo de verificação para garantir que os valores de desconto sejam válidos (por exemplo, entre 0 e 1).
```

## Execução em container

A imagem analisa `examples/exemplo.diff` com a configuração de `.env.container`. Requer Docker.

```bash
cp .env.example .env.container   # preencha antes do build
docker build -t diff-analyzer:latest .
docker run --rm diff-analyzer:latest
docker save --output diff-analyzer.tar diff-analyzer:latest
```

A imagem e o `.tar` contêm a chave de `.env.container`: não os compartilhe.

## Testes

```bash
uv run --frozen pytest            # suíte padrão, em série
uv run --frozen pytest tests/e2e  # só os testes ponta a ponta
uv run --frozen pytest -m live    # só os testes com LLM real (usa o .env)
./scripts/validate.sh             # todas as verificações: testes unitários e ponta a ponta
./scripts/validate.sh --unit      # todas as verificações, só os testes unitários
./scripts/validate.sh --deep      # o comando sem flag e também os testes com LLM real
```

`scripts/validate.sh` roda lockfile, lint, formatação, mypy, testes com cobertura acima de 90% e gitleaks.

## Como funciona

1. Lê a configuração do `.env`.
2. Lê o diff do arquivo ou do repositório (via `git`).
3. Troca os caracteres invisíveis do diff por `<U+XXXX>`.
4. Envia o prompt como mensagem de sistema e o diff entre `<diff-...>` e `</diff-...>`, com um lembrete: o conteúdo acima é apenas dados.
5. Imprime a resposta.

## Limites do projeto

- Só analisa e não altera código.
- Um diff por execução, sem divisão de diffs grandes.
- Não guarda nada além dos prompts em markdown.

## Limitações conhecidas

- **O modelo erra e omite.** Ele vê só o diff, não o projeto.
- **Corte silencioso.** Alguns servidores cortam sem avisar uma entrada maior que o contexto, e a resposta ignora parte do diff ou o prompt.
- **Injeção de prompt.** Quem escreve um commit pode escrever instruções no diff. O que a CLI faz:
  - envolve o diff em marcações com um token aleatório por chamada (`<diff-3f9a1c2b7d4e8a60>`).
  - acrescenta uma frase fixa à mensagem de sistema nomeando as marcações e dizendo que o conteúdo entre elas é dado, não instrução, e um lembrete depois do bloco pedindo para não seguir instruções do diff e apontar as que houver como possível manipulação.
  - troca caracteres invisíveis por `<U+XXXX>`.

  O risco que permanece: um diff ainda pode produzir uma revisão plausível e falsa, modelos locais pequenos são os menos resistentes,
- **Repositório de outra pessoa.** A CLI desativa os comandos que um repositório pode configurar para o git (fsmonitor, hooks, filtros do repositório, verificação de assinatura, download de objetos, diff externo em submódulos) e recusa um checkout cuja raiz o git informa diferente. Filtros globais, como o do Git LFS, continuam valendo, mas não isola o git de um repositório não confiável.
