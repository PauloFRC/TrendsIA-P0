# Relatório de execução: diff-analyzer

## Evolução por nível

### Básico (`p0-basico`)

CLI que envia um diff (arquivo ou repositório git) a uma LLM e imprime a análise.

| Commit | `validate.sh` |
| --- | --- |
| `e9ef152` | Falha (mypy) |
| `a226bf7` | 8 testes, 100% |
| `79227c4` | 40 testes, 99,09% |
| `74eebc5` | 96 testes, 99,11% |
| `aacc991` | 117 testes, 98,91% |
| `266b27b` | 139 testes, 99,10% |
| `174fd55` | Falha (`ruff format`) |
| `cda72cb` | 155 testes, 99,26% |
| `15a53ca` | 157 testes, 99,28% |
| `46106e5` | 160 testes, 99,28% |
| `4af3d63` | 196 testes, 99,39% |
| `06d5e2c` | 197 testes, 99,23% |

### Intermediário (`p0-intermediario`)

Em andamento.

- Entrada vazia ou fora do formato de diff recusada .
- Bytes inválidos em UTF-8 substituídos com aviso e conteúdo de patches binários removido.
- Erros do SDK traduzidos em mensagens claras.
- Timeouts do `.env` aplicados com até 2 novas tentativas.
- `--verbose` com logs sem segredos.
- Testes da matriz de erros HTTP com transporte simulado.

### Avançado (`p0-avancado`)

Em andamento.

- Servidor HTTP para os testes e suíte ponta a ponta.
- Injeção de prompt tratada, incluindo benchmark.

## Decisões principais

| Decisão | Alternativa considerada | Justificativa |
| --- | --- | --- |
| Entrada: arquivo `.diff` ou repositório git, num único argumento `SOURCE` | stdin, GitPython | Cobre o diff recebido pronto e as mudanças locais. O `git` roda via `subprocess`, sem dependência extra. |
| Acesso ao LLM: SDK `openai` com `base_url` configurável | `litellm`, `httpx` direto | Um só código para qualquer endpoint compatível com a API da OpenAI. |
| Configuração só pelo `.env`, com `LLM_AUTH` explícito (`required` ou `none`) | Ambiente mais `.env`; inferir a autenticação pela URL | Mesma pasta, mesma configuração. Gateways locais podem exigir chave e servidores remotos podem não exigir, então a URL não decide. |
| Mensagens de erro só com dados da aplicação: número da linha do `.env`, endpoint como esquema, host e porta, nome do modelo, status HTTP | Repassar a mensagem do SDK ou do servidor | Qualquer parte da entrada pode conter um segredo, e as mensagens vão para logs e capturas de tela. |
| Validação: `validate.sh` antes de cada commit (lockfile, ruff, mypy, pytest com cobertura acima de 90%, gitleaks) | pre-commit ou serviço de CI | Um só comando local, sem serviço externo. |
| Injeção de prompt: marcações com token aleatório por chamada, frase de dados fixa em toda chamada e caracteres invisíveis trocados por `<U+XXXX>` | Delimitadores fixos `<diff>`/`</diff>`, pedir no prompt padrão que o modelo ignore instruções | Um `</diff>` escrito no diff fechava o bloco e o que vinha depois podia ser lido como instrução, tags Unicode, caracteres de largura zero e controles de direção de texto levavam instruções que a pessoa não vê. |

## Testes e resultados

Validação completa sobre `e8ec19f` (2026-12-04). As execuções com LLM real foram feitas sobre `46106e5`.

| Teste | Entrada ou situação | Resultado esperado | Resultado obtido |
| --- | --- | --- | --- |
| Validação completa | `./scripts/validate.sh` | Todos os gates passam | 325 testes, cobertura 99,35% |
| Ambiente limpo | Container Debian, LLM local `qwen2.5-coder:7b` | Instala, executa e `validate.sh` passa | 325 testes, 99,35% |
| Entrada válida | `examples/exemplo.diff`; `. --commit 15a53ca` | Análise em português, exit 0 | Exit 0 nos dois, quatro seções em português |
| Reprodutibilidade | Mesmo arquivo duas vezes | Saídas iguais (não garantido) | Idênticas e iguais ao exemplo do README |
| Sem chamada real (simulado) | Diff vazio com `FakeLLMClient` | Erro, fake nunca chamado | Passou, 0 chamadas |
| Argumentos inválidos | Sem `SOURCE`; `--staged --commit HEAD` | Exit 2 | Exit 2 |
| Entrada vazia ou inválida | Arquivo só com espaços, arquivo inexistente, referência git inválida | Exit 3 com orientação | Exit 3, ex.: `O diff está vazio; não há nada para analisar.` |
| Entrada fora do formato | Texto comum (`malformed.diff`) e hunks corrompidos | Exit 3 sem chamar o LLM | **Falhou inicialmente** (exit 0, texto analisado). Corrigido: exit 3 com orientação, 0 chamadas ao cliente |
| Configuração inválida | `LLM_MODEL=`, `LLM_AUTH=talvez`, git fora do `PATH` | Exit 4, sem exibir valores | Exit 4, ex.: `LLM_AUTH (use required ou none)` |
| Credencial ausente | `LLM_AUTH=required`, chave vazia | Exit 4 | **Falhou:** traceback, exit 1. Corrigido e reexecutado sobre `06d5e2c`: exit 4 com mensagem clara, sem traceback |
| Credencial inválida (simulado) | Stub responde 401 | Exit 5, chave não aparece | Exit 5, chave ausente da saída |
| Falha de comunicação | Porta fechada | Exit 6 | Exit 6: `Não foi possível falar com o LLM ...` |
| Timeout (simulado) | Transporte levanta timeout em todas as tentativas | 2 novas tentativas, exit 6 | Exit 6: `... não respondeu a tempo ...`, com um aviso por tentativa |
| LLM indisponível (simulado) | HTTP 429 e 5xx em todas as tentativas | 2 novas tentativas, exit 7 | Exit 7: `... está indisponível ou sobrecarregado ...` |
| Erro do LLM | Modelo inexistente (404) e contexto excedido (400) | Exit 7 | Exit 7, mensagem de contexto |
| Resposta vazia (simulado) | LLM responde com texto vazio | Exit 7, nada no stdout | Exit 7: `O LLM retornou uma resposta vazia para o modelo ...` |
| Interrupção (simulado) | Ctrl+C durante a chamada | Exit 130, sem traceback | Exit 130: `Interrompido pelo usuário.` |
| Validação completa | `./scripts/validate.sh` | Todos os gates passam | 470 testes em 9,7 s, cobertura 99,39% |

## Falhas e limitações

### Corte silencioso do diff

- **O que aconteceu:** com 4096 tokens de contexto no servidor local, um diff de 25367 caracteres voltou com HTTP 200 e só 2050 tokens lidos. A resposta cobriu somente parte dos arquivos.
- **Como foi identificado:** execução real com um diff grande; a análise não citava vários arquivos, e a contagem de tokens lidos era muito menor que o diff.
- **Como foi tratado:** quando o servidor informa contexto excedido (HTTP 400), a CLI sai com exit 7 e pede um diff menor. O corte sem aviso está documentado nas limitações do README.
- **Por que permanece:** o servidor responde HTTP 200 sem indicar o corte, então a CLI não tem como detectá-lo.

### Texto comum aceito como diff (corrigido)

- **O que aconteceu:** um arquivo de texto comum era aceito como entrada e enviado ao LLM (exit 0); a dependência `unidiff` estava declarada mas não era usada.
- **Como foi identificado:** teste manual com texto comum e revisão do código feita por um painel de modelos.
- **Como foi tratado:** o diff é validado com `unidiff.PatchSet` antes da chamada ao LLM. Texto comum ou hunks corrompidos saem com exit 3 e uma mensagem fixa sobre o formato esperado. Diffs git sem hunks (renomeação, permissão, binários) e `git format-patch` continuam aceitos.

### Timeout de conexão é testado apenas no Linux

- **O que acontece:** o teste de timeout de conexão do stub só roda no Linux. Em outros sistemas ele é pulado.
- **Por que permanece:** é a melhor forma de provocar um timeout de conexão de forma determinística.

### Segredos em mensagens de erro (corrigido)

- **O que aconteceu:** uma chave colada no lugar da linha `LLM_API_KEY=` inteira aparecia no erro como nome de chave desconhecida, e o caminho da URL do endpoint, que pode conter token, aparecia nos erros de conexão e autenticação.
- **Como foi identificado:** auditoria do código feita com IA.
- **Como foi tratado:** erros do `.env` apontam só o número da linha, e o endpoint aparece só como esquema, host e porta. Um teste confirma que nenhuma mensagem de erro carrega segredos.

### Configurações do SDK vindas do shell (corrigido)

- **O que aconteceu:** o SDK `openai` lê `OPENAI_CUSTOM_HEADERS`, `OPENAI_ORG_ID` e `OPENAI_PROJECT_ID` do ambiente. Um `OPENAI_CUSTOM_HEADERS` com `Authorization` substituía a chave do `.env` e enviava essa credencial.
- **Como foi identificado:** auditoria do código feita com IA.
- **Como foi tratado:** depois de criar o cliente do SDK, organização, projeto e cabeçalhos do shell são zerados. O teste define essas variáveis e compara a requisição inteira com a de um ambiente limpo, nos dois modos de autenticação.

### Comandos do Git definidos pelo repositório (parcialmente corrigido)

- **O que aconteceu:** ao gerar um diff de um repositório recebido como pasta, o Git podia executar comandos definidos pelo próprio repositório.
- **Como foi identificado:** revisão de segurança do caminho que lê repositórios git.
- **Como foi tratado:** a CLI desativa o monitor de arquivos, os hooks e a verificação de assinaturas durante a geração do diff, neutraliza filtros do repositório, impede a busca de objetos ausentes e mostra só as mudanças de referência dos submódulos. Também confirma que a raiz do diretório de trabalho coincide com a entrada `.git` mais próxima.
- **Por que permanece:** não é um isolamento completo do Git. Filtros da configuração do usuário ou do sistema ainda são usados, e isolá-los exigiria ignorar a configuração do próprio usuário.

## Uso de IA no desenvolvimento

O harness Oh-My-Pi (OMP) foi o principal utilizado. Claude Opus 5.5 foi o agente principal. O GPT 6.1 Sol ajudou com revisão das entregas durante as sessões, como advisor do OMP, e também em sessões separadas, como revisor independente.

| Ferramenta | Tarefa delegada | Resultado aproveitado | Correções ou alterações | Verificação |
| --- | --- | --- | --- | --- |
| Claude Opus 5.5 | Recomendar a stack | SDK `openai`, ruff, gitleaks | `respx` e `typer` descartados | Pesquisa e verificação do desenvolvedor |
| Claude Opus 5.5 | Detalhar a especificação e dividi-la em tarefas por nível | Regras de entrada, credenciais, códigos de saída e testes | stdin retirado do escopo, simplificação do código, mudança de arquitetura | Revisão do desenvolvedor |
| Claude Opus 5.5 | Implementar com TDD | Código de `src/`, testes | `cli.py` simplificado, código com provedor neutro | Testes falhando antes da mudança |
| GPT 6.1 Sol (advisor do OMP) | Revisar cada entrega durante a sessão | Testes faltando ou mal formulados (ex.: comparar o texto exato da mensagem de erro não provava que segredos ficam fora dela), validações faltando (`${VAR}` do `.env` lido do ambiente), melhorias na execução | Sugestões conferidas uma a uma; as fora do escopo da entrega viraram tarefas separadas ou foram descartadas | Testes de regressão falhando antes da correção |
| GPT 6.1 Sol (revisor independente) | Buscar melhorias e ideias de testes mais robustos nas mudanças não commitadas | Casos de testes novos, diff preservado byte a byte, `.env` malformado, asserts frágeis | Casos repetidos ou fora do escopo descartados; asserts frágeis reescritos para checar o comportamento | Testes novos bem-sucedidos antes da implementação de features |

## Reflexão final

- **Principal aprendizado:**
Embora o projeto seja uma ideia bem simples, para atingir um nível de qualidade alto, considerando segurança dos dados, reprodutibilidade e experiência de usuário, uma série de boas práticas tiveram que surgir. Nesse caso, mesmo tendo experiência com uv, aprendi mais sobre o uso do `--frozen` para garantir versões fixas, sobre constantemente atualizar o AGENTS.md para dar contexto para as LLMs considerando os padrões que queria para o projeto. Também verifiquei a importância de revisar manualmente o código linha a linha para entender o que estava sendo construído, visto que muitas vezes a IA seguia em direções diferentes do que eu estava buscando, e também vi como é mais complicado do que eu esperava garantir que informações sensíveis não apareçam nas saídas.

- **Competência mais desenvolvida:**
Segurança de informações sensíveis, visto que primeiramente acreditava que usando somente .env as informações estariam seguras, mas pesquisando mais a fundo vi como havia outras práticas importantes de segurança, como evitar mensagens de erro automáticas sem validação e uso de Gitleaks.

- **Aspecto que ainda precisa ser aprimorado:**
Um dos principais problemas é em relação a limite de contexto do servidor e possibilidade de prompt-injection. Atualmente não há como detectar quando o servidor corta um diff maior que o contexto sem avisar. Para a injeção de prompt, a CLI agora envolve o diff em marcações com token aleatório, acrescenta uma regra de dados a toda chamada e troca caracteres invisíveis por `<U+XXXX>`, mas isso não resolve o problema: um diff ainda pode produzir uma revisão plausível e falsa.
