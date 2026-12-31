# Planejamento: orquestração de tasks por playbooks

Situação: implementado em 30/12/2026. Configuração: [`orchestration.yaml`](../skills/deleg/orchestration.yaml). O PyYAML vem embutido em `scripts/_vendor/`.

> Em 31/12/2026 a skill passou de `/task` para `/deleg`, com instalação global e tasks por projeto. Veja "Uso por projeto".

## Uso por projeto

| O quê | Onde |
|---|---|
| Skill | `~/.claude/skills/deleg`, link para `skills/deleg` do clone deste repositório |
| Tasks, custos e métricas | `<projeto>/.deleg/` |
| Playbooks padrão | `orchestration.yaml` da skill |
| Playbooks do projeto (opcional) | `<projeto>/orchestration.yaml`, que substitui o padrão por inteiro |

**Raiz do projeto:** subindo a partir da pasta atual, a primeira com `.deleg/` ou `.git`; se não houver, a pasta atual. `$HOME` e `/` não contam. Para ter tasks separadas em uma subpasta de um repositório, crie nela um `.deleg/`.

**Git:** o primeiro `create` grava `.deleg/.gitignore` com `*`. Para versionar as tasks, esvazie esse arquivo, sem apagá-lo.

**Permissões:** comandos de build e teste variam por projeto: libere-os no `.claude/settings.json` do projeto ou no `allowed_tools` da task, não no YAML padrão.

**Comandos:** `/deleg <texto livre>`, `new-task`, `run-task <id>`, `run-all`, `resume-task <id>`, `status` e `dashboard`. Os que agem sobre uma task terminam em `-task`.

**Dashboard:** um só para todos os projetos, com um filtro na tela: todos somados ou um projeto, no quadro e nas métricas. A escolha fica salva no navegador, fora da URL. `create`, `exec` e o próprio dashboard anotam o projeto em `~/.local/state/deleg/projects.json` (ou em `$XDG_STATE_HOME`). É só um índice: pastas que sumirem são ignoradas, e ele pode ser apagado, pois cada projeto volta a aparecer quando for usado.

## Objetivo

Hoje o `task.py exec` executa cada task com uma única chamada ao `claude -p`. Com a orquestração, a task passa por duas decisões:

1. **Roteamento:** qual playbook usar. As regras `when` do YAML descrevem os casos, e um modelo barato escolhe a que se aplica.
2. **Fases:** o playbook leva a task por várias fases, cada uma com seu modelo, e ela pode avançar, voltar ou pausar conforme o resultado.

Nos dois casos o modelo só informa o que se aplica (`rule` ou `outcome`), e o YAML decide o destino (`playbook` ou `goto`). O motor não conhece nenhum playbook ou fase pelo nome: criar ou alterar um flow exige mexer só no YAML.

## Decisões tomadas

| Tema | Decisão |
|---|---|
| Configuração | Um só arquivo, `orchestration.yaml`, na skill ou na raiz do projeto: regras, tiers, fases e playbooks |
| Código | Novo `orchestrate.py`; o `task.py` não lê YAML nem conhece playbooks |
| Escolha do playbook | Automática na primeira execução, com opção de definir à mão |
| Contexto entre fases | Cada fase declara `returns`; o motor grava o resultado na pasta da task |
| Sessão | Sempre nova, inclusive em retornos, novas tentativas e após pausas |
| Ao abortar | Os arquivos do projeto ficam como estão |
| Leitura do YAML | PyYAML, só no `orchestrate.py`; o resto usa a biblioteca padrão |
| Após a escolha | Executa direto; o playbook e o motivo aparecem no resultado |
| Projeto sem `orchestration.yaml` | Usa o padrão da skill |

Um arquivo só, porque as regras citam os playbooks e os playbooks citam as fases: separados, seriam validados juntos de qualquer forma.

## Divisão do código

| Script | Responsabilidade |
|---|---|
| `task.py` | Tasks, dependências, status, trava, custo, relatório e a chamada ao `claude` |
| `orchestrate.py` | YAML, roteamento, fases, pausas e retomada |
| `metrics.py` | Registro permanente (`metrics.jsonl`) e agregação para o dashboard |
| `dashboard.py` | Exibição, somente leitura |
| `compat.py` | Diferenças entre Linux, macOS e Windows |

`orchestrate.py` importa `task.py`, como o `dashboard.py` já faz; o contrário nunca acontece. Do lado do `task.py`:

- `run_claude()` faz a chamada ao `claude`, com timeout opcional, para os dois scripts;
- `exec` recusa task com `playbook` preenchido e indica o `orchestrate.py`;
- se a task tem `state.json` (flow iniciado), `set --status pending` é recusado e indica o `resume`;
- se a task tem `state.json`, `recover()` a marca como `blocked`, e não `failed`, para que possa ser retomada.

## Configuração

```yaml
version: 1

router: { tier: cheap }    # modelo que escolhe a regra

# A primeira regra que se aplica vence. A última é o padrão.
orchestration:
  - { when: "Só altera textos ou documentação, sem código", playbook: single }
  - { when: "Mexe em autenticação, permissões, segredos ou dados sensíveis", playbook: code-security-review }
  - { when: "Mudança de código pequena e localizada, de baixo risco", playbook: code-build }
  - { when: "Qualquer outro caso", playbook: code-build-test-review }

tiers: ...
defaults: ...
phases: ...
playbooks:
  single:                  # uma única execução
    name: Single run
    max_cost_usd: 2
    phases: [code]
  code-build: ...
```

A ordem importa: uma mudança pequena em autenticação se encaixa em duas regras, e a de segurança deve vencer. Por isso, as regras de maior risco vêm antes das mais baratas.

## Roteamento

O `orchestrate.py exec` define o playbook assim, parando no primeiro caso que se aplica:

1. A task já tem `playbook` no front matter: usa esse.
2. Há uma única regra: usa o playbook dela, sem chamar o modelo.
3. Chama o modelo do `router` para escolher a regra.

Na chamada ao modelo:

- **Entrada:** título e README da task, sem a seção `Resultado`, e as regras numeradas. Os nomes dos playbooks não são enviados, para que a escolha dependa só dos `when`.
- **Instrução:** escolher a primeira regra que se aplica e, na dúvida, a última.
- **Saída:** `rule`, um enum com os números das regras, e `reason`, uma frase.
- **Ferramentas:** nenhuma (`--tools ""`). O roteador decide só pelo texto, então o README precisa ser claro.
- **Momento:** só depois de conferir dependências, status e campos por preencher, para não pagar por uma task que não pode rodar.

O playbook escolhido é gravado no front matter. A regra, o motivo e o custo ficam em um run com `phase: route`, que entra no relatório e no `max_cost_usd`. Durante o roteamento a task continua `pending`; se ele for interrompido, basta rodar de novo.

**Se o roteador falhar** (crash, timeout ou saída inválida), tenta mais uma vez (exceto se o orçamento acabou) e depois encerra com erro, mantendo a task `pending`. Não usa o playbook padrão: uma falha técnica não diz nada sobre a task, e o usuário pode definir o playbook à mão.

A escolha vale até o flow começar. Depois disso, trocar de playbook exige recomeçar com `exec --force --playbook`.

## Arquivos da task

```
.deleg/001-exemplo/
  README.md         # front matter ganha playbook
  playbook.json     # cópia do flow, já mesclada, feita ao iniciar o flow
  state.json        # fase atual, visitas, tentativas e motivo da pausa
  phases/
    02-code.md      # resultados, nunca sobrescritos
    03-build.md
    04-user.md      # resposta do usuário a uma pausa
```

Custos e histórico ficam fora da pasta, em `.deleg/metrics.jsonl` (veja "Métricas").

- Só o motor grava nesses arquivos, então fases `readOnly` também registram resultado.
- `phases/` e os runs usam a mesma numeração. Pode haver saltos: roteamento e erro técnico não geram resultado, e a resposta do usuário não gera run.
- A cópia do playbook isola a task de edições posteriores no YAML. É JSON para que o dashboard a leia sem PyYAML.
- `state.json` é gravado antes de a task passar a `running`, para que uma interrupção sempre possa ser retomada.
- `model` e `max_budget_usd` da task são ignorados quando há playbook: valem os do tier. O modelo usado fica em cada run.

## Métricas

`.deleg/metrics.jsonl` guarda, para todas as tasks, um evento por linha: situação da task (`task`), execuções (`run_start`, `run_end`) e percurso do flow (`start`, `move`, `pause`, `resume`, `finish`, `abort`). O arquivo só recebe acréscimos.

- **Pastas descartáveis:** a pasta de uma task concluída pode ser apagada. Custos, tokens e fluxo continuam no dashboard, a dependência continua atendida e o número não é reutilizado. As dependentes, porém, deixam de receber o resultado dela: apague só depois que terminarem.
- **Percurso:** cada `move` é `advance`, `return`, `skip` (inclui terminar antes da última fase) ou `retry` (erro técnico). `by` diz se foi o playbook (`flow`) ou o usuário (`user`).
- **Tokens:** separados em entrada, saída, escrita e leitura de cache. Ficam desconhecidos em timeout ou interrupção.
- **Gravação:** os eventos do flow são gravados depois do `state.json`. Uma linha danificada é ignorada, sem afetar as demais.
- **Saldo:** `max_cost_usd` é calculado a partir deste arquivo. Não o apague com um flow em andamento ou pausado.

## Execução de uma fase

1. **Prompt:** README da task, `instructions`, lista de `outcomes` com seus `when`, resultados das dependências, último resultado na íntegra e, dos anteriores, só o resumo e o caminho. Após um retorno ou nova tentativa, avisar que pode haver arquivos alterados pela metade.
2. **Schema:** gerado a partir da fase. `outcome` é um enum com as chaves de `outcomes`; `summary`, `question` e cada item de `returns` são textos.
3. **Permissões:** `allowed_tools` da task somado ao da fase. Com `readOnly: true`, bloquear também `Edit`, `Write` e `NotebookEdit` e usar o modo de permissão `default`, pois `acceptEdits` liberaria `rm`, `mv` e `sed -i`. O prompt lista o que está liberado e pede comandos simples: comandos encadeados são negados mesmo quando cada parte é permitida.
4. **Orçamento:** o menor valor entre o do tier e o saldo de `max_cost_usd`.
5. **Gravação:** run, depois resultado, depois `state.json`. Só então seguir para o destino.

A regra atual do prompt, de devolver `done` só com todos os critérios da task atendidos, passa a valer para o objetivo da fase. Sem isso, `code` nunca concluiria antes de `test`.

## Para onde a task vai

| Situação | Destino |
|---|---|
| Agente devolveu um `outcome` | O `goto` correspondente |
| `done` com `approval: true` | Pausa; ao aprovar, segue o `goto` de `done` |
| Crash, timeout ou saída inválida | Repete a fase até `max_retries`, depois pausa |
| Orçamento da fase esgotado | Pausa, sem repetir |
| `max_visits` ou `max_cost_usd` atingido | Pausa |
| Processo interrompido | Pausa na mesma fase |
| `next` na última fase, ou `end` | Conclui o flow |

- Depois de um retorno, o fluxo segue a ordem normal da lista: `review` → `code` → `build` → `test` → `review`.
- Novas tentativas e retomadas após pausa não contam como visita.
- Run com custo desconhecido consome do saldo o teto do tier, para o limite não ser furado.

### Status

Os status atuais são mantidos: em execução é `running`, pausada é `blocked` (com `blocked_reason`), abortada é `failed` e flow concluído é `review`, para a conferência final que a skill já faz. A fase fica só no `state.json`, o que evita confundir a fase `review` com o status `review`.

Ao pausar ou concluir, o motor atualiza a seção `Resultado` do README, da qual dependem as tasks com `depends_on`.

## Comandos

```
orchestrate.py check                            # valida o YAML; lista regras e playbooks
orchestrate.py route <id>                       # só escolhe o playbook, sem executar
orchestrate.py route <id> --playbook code-build # define à mão, sem chamar o modelo
orchestrate.py exec <id>                        # escolhe, se preciso, e executa até concluir ou pausar
orchestrate.py exec <id> --force [--playbook X] # recomeça da primeira fase
orchestrate.py resume <id> --answer "..."       # responde e repete a fase
orchestrate.py resume <id> --approve            # aprova e segue
orchestrate.py resume <id> --goto code [--answer ".."]  # manda para outra fase
orchestrate.py resume <id> --abort
```

`create`, `plan`, `set` e `report` continuam no `task.py`.

- A skill passa a usar sempre `orchestrate.py exec`.
- `route <id>` refaz a escolha se já houver uma; é recusado se o flow já começou.
- `resume` só registra a decisão e devolve a task para `pending`; quem executa é o `exec`.
- `resume <id>` sem opções repete a fase, salvo se a pausa espera aprovação.
- Se a conferência final reprovar um flow concluído, `--goto code --answer "o que falta"` o reabre.
- Rejeitar uma aprovação é usar `--goto` com o motivo em `--answer`.
- Retomar após `max_visits` libera mais uma visita. Após `max_cost_usd`, exige `--budget` com o novo limite.
- `exec --force` mantém o playbook, salvo se `--playbook` indicar outro, e faz uma nova cópia dele. O histórico é mantido, mas `max_cost_usd` conta só os runs do novo início em diante. Também é exigido para reexecutar uma task abortada.

## Validação do YAML

Rejeitar, com mensagem que diga onde está o erro:

- chave desconhecida (pega erros de digitação), chave repetida ou `version` não suportada;
- `orchestration` ausente ou vazia, ou regra sem `when` ou `playbook`;
- `playbook`, `tier`, `uses` ou `goto` inexistente no contexto em que é usado;
- id de fase repetido no playbook, ou igual a `next`, `pause`, `end`, `user` ou `route`;
- id fora de `[a-z0-9-]`, pois ele vira nome de arquivo;
- fase sem `instructions`, `tier` ou outcome `done`, ou `returns` usando `outcome`, `summary` ou `question`;
- limites que não sejam positivos (`max_retries` pode ser zero).

O `goto` é validado por playbook, não na biblioteca: um flow sem `code` precisa redefinir o destino de `failed` em `build`.

## Verificação

- **Testes automáticos:** `python3 -m unittest discover -s skills/deleg/tests`.
- **Roteamento com o `claude` de verdade:** dez tasks de exemplo caíram na regra esperada, incluindo mudanças pequenas em autenticação. Cada escolha custou cerca de US$ 0,001.
- **Flows com o `claude` de verdade:** corrigir uma função de uma linha custou US$ 0,16 com `code-build` e US$ 0,48 com `code-build-test-review`. O custo do relatório foi igual à soma dos runs. É uma amostra pequena: os orçamentos do YAML foram mantidos e ainda são estimativas.

## Riscos

- **Playbook errado:** uma task arriscada pode cair em um flow sem revisão. A ordem das regras e o padrão completo reduzem o risco; `route` permite conferir antes de executar.
- **Permissões de comando:** o executor nega o que não está liberado, então `build` e `test` pausariam logo de início. Preencha `allowed_tools` com os comandos do projeto antes de usar.
- **`readOnly` não é garantia total:** um comando de shell liberado ainda pode alterar arquivos.
- **Perda de contexto:** com sessões novas, o que não estiver em `returns` nem no código se perde.
- **Sem git:** o projeto não é um repositório, então `review` depende do que `code` informar em `changes`.

## Fora do escopo

Playbook montado pelo modelo, troca automática de playbook no meio do flow, fases em paralelo, fases que sejam só um comando (sem modelo), condições além do `outcome` e execução de mais de uma task ao mesmo tempo.
