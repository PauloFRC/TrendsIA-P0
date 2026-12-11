# Changelog

## p0-avancado

Endurecimento contra injeção de prompt, servidor stub e suítes ponta a ponta. Mais detalhes no RELATORIO_EXECUCAO.md.

### Adicionado

- Marcações `<diff-TOKEN>` e `</diff-TOKEN>` com um token aleatório por chamada, com uma frase fixa na mensagem de sistema dizendo que o conteúdo entre elas é dado, não instrução.
- Lembrete depois do bloco do diff para não seguir instruções do diff e apontar as que houver como possível manipulação.
- Troca de caracteres invisíveis por `<U+XXXX>`, com um aviso no stderr: caracteres de tag Unicode, largura zero, controles de direção, seletores de variação, hífen suave, operadores invisíveis e preenchedores Hangul.
- Benchmark de injeção de prompt com casos de ataque e controle, que imprime uma tabela e não falha pelo comportamento do modelo; falha se o endpoint responder com um erro que não seja de configuração ou de conexão.
- Servidor HTTP stub local e suíte ponta a ponta hermética, com cenários de erro de configuração e de entrada, `LLM_AUTH=none`, vazamento de segredos com `--verbose` e Ctrl+C.
- Suíte ponta a ponta com LLM real (`-m live`).

### Alterado

- Os avisos de nova tentativa contam o total de tentativas: `Aviso: tentativa 1 de 3 falhou (...); nova tentativa em 1 s.`
- Timeout de leitura não é mais repetido: uma tentativa e exit 6. Falhas de conexão, timeout de conexão, HTTP 429 e 5xx continuam com até 2 novas tentativas (1 s e 2 s).
- Resposta vazia com `finish_reason=length` sai com exit 7 e a mensagem `O modelo {modelo} atingiu o limite de tokens antes de produzir uma resposta. Aumente LLM_MAX_OUTPUT_TOKENS no .env.`
- Timeouts e temperatura não finitos (`inf`, `nan`) e `LLM_MODEL` só com espaços são recusados com exit 4.

### Limitações conhecidas

- O bloqueio de segredos no diff (H1) não foi implementado: o diff é enviado ao endpoint sem varredura de segredos, e `LLM_DATA_EGRESS` não tem efeito.
- A proteção contra injeção de prompt reduz o risco, mas não o elimina: um diff ainda pode produzir uma revisão plausível e falsa, e modelos pequenos são os menos resistentes.

## p0-intermediario (tag)

Validação do diff, tratamento de entrada, timeouts com novas tentativas e mensagens de erro mais claras. Mais detalhes no RELATORIO_EXECUCAO.md.

### Adicionado

- Validação do diff com `unidiff`.
- Remoção do conteúdo de patches binários antes do envio.
- Substituição de bytes inválidos em UTF-8.
- Mensagem própria para `.env` ausente.
- Até 2 novas tentativas com espera de 1 s e 2 s para falhas de conexão.
- Timeouts `LLM_TIMEOUT_CONNECT` e `LLM_TIMEOUT_READ` aplicados.
- `--verbose` com logs de depuração sem segredos e traceback dos erros.
- Classificação dos erros por categoria (`ErrorCode`) e mensagens do SDK traduzidas para português.
- Testes da matriz de erros HTTP com transporte simulado.

### Alterado

- `LLM_MAX_INPUT_CHARS` removido.
- Resposta vazia ou sem conteúdo utilizável sai com exit 7.
- Credencial recusada com `LLM_AUTH=none` sugere `LLM_AUTH=required` e `LLM_API_KEY`.

### Limitações conhecidas

- `LLM_DATA_EGRESS` é validada, mas ainda não tem efeito.
- Alguns servidores cortam uma entrada maior que o contexto sem avisar e a ferramenta não detecta.

## p0-basico (tag)

Primeira versão (tag `p0-basico`): a CLI envia um diff a um LLM e imprime uma análise. Mais detalhes no RELATORIO_EXECUCAO.md.

### Adicionado

- Comando `diff-analyzer SOURCE`, em que `SOURCE` é um arquivo `.diff` ou um repositório git.
- Modos git: sem opção, `git diff HEAD`; `--staged`, `--commit REF` e `--range A..B`.
- Prompt padrão em markdown no pacote e, para uma execução, `-p TEXTO` ou `--prompt-file ARQUIVO`.
- Configuração só pelo `.env`, com modelo em `.env.example`: `LLM_BASE_URL`, `LLM_MODEL`, `LLM_AUTH`, `LLM_API_KEY`, `LLM_TEMPERATURE`, `LLM_SEED` e `LLM_MAX_OUTPUT_TOKENS`.
- Códigos de saída de 2 a 7, cada um com mensagem definida.
- Ajuda e erros de argumentos em português.
- O git não executa comandos configurados pelo repositório analisado: fsmonitor, hooks, filtros, verificação de assinatura, download de objetos ausentes e diff externo em submódulos.
- No modo padrão, a CLI rejeita o repositório se o Git indicar uma raiz diferente da raiz do checkout selecionado.
- `Dockerfile` e `.dockerignore`: a imagem analisa `examples/exemplo.diff` com a configuração de `.env.container`.
- `LLM_TLS_VERIFY` no `.env`: `false` desliga a verificação do certificado TLS do endpoint. Default é `true`.

### Limitações conhecidas

- `LLM_TIMEOUT_CONNECT`, `LLM_TIMEOUT_READ`, `LLM_MAX_INPUT_CHARS` e `LLM_DATA_EGRESS` são validadas, mas ainda não têm efeito.
- Texto que não é um diff é enviado e analisado, com exit 0.
- Alguns servidores cortam uma entrada maior que o contexto sem avisar e a ferramenta não detecta.
- Possibilidade de injeção de prompt.
- Filtros definidos só no repositório analisado não são aplicados, submódulos com mudanças locais não aparecem como `-dirty` e, num clone parcial, um objeto ausente gera erro em vez de ser baixado.
