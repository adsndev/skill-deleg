---
name: deleg
description: Cria, executa e acompanha tasks do projeto atual em .deleg/, com custo por task em .deleg/report.yml.
argument-hint: "new-task [descrição] | run-task <id> | run-all | resume-task <id> [resposta] | status | dashboard | <instruções>"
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

Os modelos e limites vêm do YAML.

Não edite `report.yml`, `metrics.jsonl`, `phases/`, `state.json`, `playbook.json` nem o `status` do README à mão.

## Qual comando

- `new-task [descrição]`: crie, sem executar.
- `run-task <id>`: execute essa task. O id pode ser só o número. Sem id, mostre as liberadas (`plan`) e pergunte qual; não execute todas.
- `run-all`: execute todas as liberadas.
- `resume-task <id> [resposta]`: veja "Retomar". Sem resposta, mostre o motivo da pausa e peça a decisão.
- `status` ou vazio: rode `plan` e mostre a situação.
- `dashboard`: rode `python3 "${CLAUDE_SKILL_DIR}/scripts/dashboard.py" --open` em segundo plano, sem aguardar o término. Ele abre a página no navegador (ou reabre a que já estiver rodando). Informe a URL que aparece na saída. É somente leitura e único para todos os projetos: um filtro na tela mostra todos somados ou só um, e a última escolha fica salva no navegador. Mostra o quadro, o consumo por playbook, fase e task, e onde os flows travam, voltam ou pulam fases.
- outro texto: são instruções. Se tratarem das tasks existentes ("desbloqueie a 003", "quanto gastei?"), resolva com o script. Se forem trabalho novo, crie a task e execute-a. Se o trabalho tiver partes realmente independentes ou sequenciais, crie uma task por parte, com `--depends-on`.

## Apagar tasks antigas

A pasta de uma task em `done` pode ser apagada: as métricas ficam em `.deleg/metrics.jsonl`. Antes, confira se as que dependem dela já terminaram, pois deixariam de receber o resultado. Só apague se o usuário pedir, e nunca o `metrics.jsonl`.

## Criar

1. Rode `create` e preencha no README Objetivo, Contexto e Critérios de aceite, trocando todos os `<!-- preencher -->`. O executor não vê esta conversa: inclua caminhos, decisões e restrições de que ele precisa.
2. Escreva critérios verificáveis (um comando, um arquivo, um comportamento). Pergunte ao usuário só se faltar algo que mude o resultado.
3. O executor pode editar arquivos, mas comandos fora das permissões do projeto são negados. Se a task precisar deles, proponha ao usuário uma lista mínima em `allowed_tools`, por exemplo `["Bash(npm test *)"]`, e só grave com a aprovação dele. Playbooks com `build` ou `test` quase sempre precisam.
4. Se o usuário indicar um playbook, defina-o com `route <id> --playbook X`. Senão, deixe o `exec` escolher.

## Executar

1. Rode `exec` do `orchestrate.py` em segundo plano (`run_in_background`), pois pode passar de 10 minutos, e aguarde a notificação de término. Uma task por vez.
2. Leia `task_status` no JSON devolvido:
   - `review`: o executor alega ter concluído. Confira cada critério de aceite nos arquivos, ou rodando a verificação. Atendidos: `set <id> --status done --reason "o que foi conferido"`. Não atendidos: `set <id> --status failed --reason "o que falta"`; se houve playbook, ofereça ao usuário voltar a uma fase com `resume <id> --goto code --answer "o que falta"`.
   - `blocked`: informe o que falta. Não amplie permissões nem desbloqueie por conta própria. Se houver `pause`, veja "Retomar".
   - `failed`: informe o motivo. Não repita automaticamente, pois cada tentativa custa dinheiro.
3. Em `run-all`, comece por `plan`, trate antes as que estiverem em `review` e execute a primeira de `ready`. Depois de cada task, rode `plan` de novo, pois uma conclusão pode liberar outras. Continue até `ready` esvaziar; uma falha não interrompe as demais.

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
