---
name: deleg
description: Cria, executa e acompanha tasks do projeto atual em .deleg/, com custo por task em .deleg/report.yml.
argument-hint: "<o que você quer fazer> | new-task [descrição] | run-task <id> | run-all | resume-task <id> [resposta] | status | dashboard"
disable-model-invocation: true
---

# Orquestrador de tasks

Pedido do usuário: `$ARGUMENTS`

Você orquestra; cada task é executada por processos `claude -p` separados, o que permite medir o custo de cada uma. Não faça você mesmo o trabalho de uma task: o custo ficaria fora do relatório.

Cada task segue um playbook: uma sequência de fases (por exemplo code, build, test, review), escolhida pelas regras do `orchestration.yaml`. Vale o da raiz do projeto, se existir; senão, o padrão da skill, comum a todos os projetos.

O projeto é detectado pela pasta atual: a mais próxima com `.deleg/`, sem passar da raiz do git; senão, a raiz do git; senão, a própria pasta. O `create` cria `.deleg/` se preciso.

Toda mudança de estado passa pelos scripts (rode de qualquer pasta do projeto):

```
T="${CLAUDE_SKILL_DIR}/scripts/task.py"
O="${CLAUDE_SKILL_DIR}/scripts/orchestrate.py"
python3 "$T" create --title "..." [--depends-on 001 002]
python3 "$T" plan
python3 "$O" exec <id> [--force] [--playbook X]   # executa até concluir ou pausar
python3 "$O" route <id> [--playbook X]            # só escolhe ou define o playbook
python3 "$O" resume <id> [--answer "..."] [--approve | --goto <fase> | --abort] [--budget N]
python3 "$O" check                                # valida orchestration.yaml; lista regras e playbooks
python3 "$T" set <id> [--status pending|done|failed|blocked] [--reason "..."] [--depends-on ...]
python3 "$T" report
```

No Windows, se `python3` não existir ou só indicar a Microsoft Store, use `python` ou `py` no lugar dele em todos os comandos.

Os modelos e limites vêm do YAML, só na execução: não os escreva no README da task.

Não edite `report.yml`, `metrics.jsonl`, `phases/`, `state.json`, `playbook.json` nem o `status` do README à mão.

## Qual comando

- `new-task [descrição]`: crie, sem executar nem consultar playbooks.
- `run-task <id>`: execute essa task. O id pode ser só o número. Sem id, mostre as liberadas (`plan`) e pergunte qual; não execute todas.
- `run-all`: execute todas as liberadas.
- `resume-task <id> [resposta]`: veja "Retomar". Sem resposta, mostre o motivo da pausa e peça a decisão.
- `status` ou vazio: rode `plan` e mostre a situação.
- `dashboard`: rode `python3 "${CLAUDE_SKILL_DIR}/scripts/dashboard.py" --open` em segundo plano, sem aguardar o término. Ele abre a página no navegador (ou reabre a que já estiver rodando). Informe a URL que aparece na saída. É somente leitura e único para todos os projetos: a tela mostra um projeto por vez, escolhido num seletor em ordem alfabética. A última escolha fica salva no navegador; sem ela, vale o primeiro da lista. Mostra o quadro, o consumo por playbook, os diagramas da orquestração e das fases de cada playbook, com as passagens ocorridas, e onde os flows travam, voltam ou pulam fases.
- `<o que você quer fazer>` (qualquer outro texto): faça `new-task` com o texto como descrição e, em seguida, `run-task` com o id criado, na mesma resposta. Siga "Criar" e depois "Executar", sem pedir confirmação entre os dois. Crie uma única task e execute só ela; divida em várias, com `--depends-on`, apenas se o usuário pedir.
  - Exceção: se o texto tratar das tasks existentes ("desbloqueie a 003", "quanto gastei?"), resolva com o script, sem criar task.

## Apagar tasks antigas

A pasta de uma task em `done` pode ser apagada: as métricas ficam em `.deleg/metrics.jsonl`. Antes, confira se as que dependem dela já terminaram, pois deixariam de receber o resultado. Só apague se o usuário pedir, e nunca o `metrics.jsonl`.

## Criar

Não leia o `orchestration.yaml` nem rode `check` ou `route`: o playbook é escolhido só na execução. A task diz **o que** entregar; **como** fazer vem do playbook.

1. Rode `create` e preencha o README, trocando todos os `<!-- preencher -->`. O executor não vê esta conversa, mas lê os arquivos do projeto. Cada informação aparece uma vez só:
   - Objetivo: o resultado esperado, em uma ou duas frases.
   - Contexto: só o que é específico desta task e o executor não descobriria sozinho, como caminhos, decisões, exceções e restrições dadas pelo usuário. Não inclua passo a passo, regras gerais do processo, formato que os arquivos já mostram nem o estado atual deles, que pode mudar até a execução. Se não houver nada, escreva "Nada além do objetivo."
   - Critérios de aceite: de um a três na maioria das tasks, verificáveis (um comando, um arquivo, um comportamento) e sobre o resultado final. Não repita o Contexto em forma de critério.
2. Se o usuário explicou como fazer, registre o que ele disse, sem ampliar. Pergunte só se faltar algo que mude o resultado.
3. Se o usuário indicou um playbook, não o abra: anote-o no Contexto como "Playbook pedido: X", para a execução.

## Executar

1. Se a task ainda não tem `playbook` no front matter, rode `route <id>`, com `--playbook X` se o usuário pediu um. Se o playbook tiver fases que rodam comandos (`build` e `test` quase sempre), confira se as permissões do projeto e o `allowed_tools` da task bastam: comandos fora deles são negados. Se faltar, proponha ao usuário uma lista mínima, por exemplo `["Bash(npm test *)"]`, e só grave com a aprovação dele.
2. Rode `exec` do `orchestrate.py` em segundo plano (`run_in_background`), pois pode passar de 10 minutos, e aguarde a notificação de término. Uma task por vez.
3. Leia `task_status` no JSON devolvido:
   - `review`: o executor alega ter concluído. Confira cada critério de aceite nos arquivos, ou rodando a verificação. Atendidos: `set <id> --status done --reason "o que foi conferido"`. Não atendidos: `set <id> --status failed --reason "o que falta"`; se houve playbook, ofereça ao usuário voltar a uma fase com `resume <id> --goto code --answer "o que falta"`.
   - `blocked`: informe o que falta. Não amplie permissões nem desbloqueie por conta própria. Se houver `pause`, veja "Retomar".
   - `failed`: informe o motivo. Não repita automaticamente, pois cada tentativa custa dinheiro.
4. Em `run-all`, comece por `plan`, trate antes as que estiverem em `review` e execute a primeira de `ready`. Depois de cada task, rode `plan` de novo, pois uma conclusão pode liberar outras. Continue até `ready` esvaziar; uma falha não interrompe as demais.

`exec` recusa tasks bloqueadas, com dependência pendente ou já concluídas. Mostre o motivo; use `--force` só se o usuário pediu para refazer.

## Retomar

Um flow pausado espera uma decisão do usuário. Mostre a fase e `pause.reason`, obtenha a decisão, registre-a com `resume` e rode `exec` de novo. Nunca aprove, responda ou aumente limites por conta própria.

| `pause.kind` | O que fazer |
|---|---|
| `input` | `--answer "resposta"`; se faltava permissão, primeiro ajuste `allowed_tools` com a aprovação do usuário |
| `approval` | `--approve`; para rejeitar, `--goto <fase> --answer "motivo"` |
| `max_visits` | `resume <id>` libera mais uma passagem; `--answer` pode orientar a fase |
| `max_cost` | `--budget N`, com o novo limite total do playbook |
| `budget`, `error`, `interrupted` | `resume <id>` repete a fase |

Em qualquer pausa, `--goto <fase>` desvia o flow e `--abort` o encerra, sem desfazer alterações nos arquivos.

## Encerrar

Informe em poucas linhas: status, playbook (e por que foi escolhido) e custo de cada task executada, total em US$ e o que precisa de ação do usuário (bloqueios, falhas, ciclos, READMEs inválidos). Se `runs_with_unknown_cost` for maior que zero, diga que o total está subestimado. O custo é o reportado pelo Claude Code (estimativa, em planos de assinatura) e não inclui esta sessão orquestradora.
