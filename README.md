# deleg

Skill do [Claude Code](https://claude.com/claude-code) que divide o trabalho de um projeto em tasks e executa cada uma em um processo `claude -p` separado, seguindo um playbook de fases (code, build, test, review) e registrando o custo de cada execução.

## Instalar ou atualizar

**Linux**

```bash
curl -fsSL https://raw.githubusercontent.com/adsndev/skill-deleg/main/install.sh | bash
```

**Windows** (PowerShell, sem precisar de administrador)

```powershell
irm https://raw.githubusercontent.com/adsndev/skill-deleg/main/install.ps1 | iex
```

Requisitos: Git, Python 3.10 ou mais novo e o Claude Code. A única dependência Python, o PyYAML, vem embutida: não é preciso `pip` nem venv.

O instalador clona o repositório em `~/.local/share/skill-deleg` (no Windows, `%LOCALAPPDATA%\skill-deleg`) e cria um link em `~/.claude/skills/deleg`. Rodar o mesmo comando de novo atualiza a skill. Se houver conflito com edições suas, ele para sem sobrescrevê-las.

## Usar

No Claude Code, dentro de um projeto:

```
/deleg <o que você quer fazer>
/deleg new-task <descrição>
/deleg run-task <id>
/deleg run-all
/deleg resume-task <id> [resposta]
/deleg status
/deleg dashboard
```

`/deleg <o que você quer fazer>` cria a task e já a executa, como `new-task` seguido de `run-task`. Para só criar, sem executar, use `new-task`. A task criada contém apenas o que você informou, reorganizado: o código não é lido e nenhuma dúvida é perguntada nessa etapa.

As tasks e os custos ficam em `.deleg/`, na raiz do projeto. Para usar playbooks próprios, copie [`orchestration.yaml`](skills/deleg/orchestration.yaml) para a raiz do projeto e edite a cópia.

No Windows, o dashboard não consegue saber se uma task em execução foi interrompida; o próximo comando `/deleg` corrige a situação dela.

## Desinstalar

Remove só o link; o clone e as tasks dos projetos são mantidos.

```bash
~/.local/share/skill-deleg/install.sh --uninstall
```

```powershell
powershell -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\skill-deleg\install.ps1" -Uninstall
```

## Desenvolver

Rode `./install.sh` (ou `install.ps1`) dentro do seu clone: o link passa a apontar para ele. Testes:

```bash
python3 -m unittest discover -s skills/deleg/tests
```

O PyYAML embutido fica em `skills/deleg/scripts/_vendor/yaml`, copiado sem alterações de `lib/yaml` do pacote oficial 6.0.5.

## Licença

[MIT](LICENSE). O PyYAML também é MIT, com [licença própria](skills/deleg/scripts/_vendor/yaml/LICENSE).
