#!/usr/bin/env bash
# Testa o install.sh em uma home temporária, clonando este repositório local.
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd -P)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
export HOME="$tmp/home" DELEG_REPO_URL="$tmp/origin"
unset XDG_DATA_HOME CLAUDE_CONFIG_DIR DELEG_HOME
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.invalid GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.invalid
mkdir -p "$HOME/.claude/skills" "$DELEG_REPO_URL"
cp -R "$here/install.sh" "$here/install.ps1" "$here/skills" "$DELEG_REPO_URL"
origin() { git -C "$DELEG_REPO_URL" "$@"; }
origin init -q && origin add -A && origin commit -qm 1
link="$HOME/.claude/skills/deleg" clone="$HOME/.local/share/skill-deleg"
piped() { (cd "$tmp" && bash -s -- "$@" < "$here/install.sh"); }
ok() { echo "ok: $1"; }

ln -s "$tmp/sumiu" "$link"
piped
[ "$(readlink "$link")" = "$clone/skills/deleg" ] && [ -f "$link/SKILL.md" ]; ok "instala e troca link quebrado"

python3 -I -S "$link/scripts/orchestrate.py" --project "$link" check >/dev/null; ok "funciona sem pacotes do sistema"

echo "# novo" >> "$DELEG_REPO_URL/skills/deleg/orchestration.yaml"
origin commit -qam 2
piped
grep -q "# novo" "$link/orchestration.yaml"; ok "atualiza"

echo "# local" >> "$link/orchestration.yaml"
echo "# remoto" >> "$DELEG_REPO_URL/skills/deleg/orchestration.yaml"
origin commit -qam 3
if piped; then echo "deveria falhar"; exit 1; fi
grep -q "# local" "$link/orchestration.yaml"; ok "não sobrescreve edição local"

piped --uninstall
[ ! -L "$link" ] && [ -d "$clone" ]; ok "desinstala"

mkdir "$link" && echo meu > "$link/x"
if piped; then echo "deveria falhar"; exit 1; fi
if piped --uninstall; then echo "deveria falhar"; exit 1; fi
[ -f "$link/x" ]; ok "preserva pasta real"

rm -r "$link"
"$DELEG_REPO_URL/install.sh"
[ "$link/SKILL.md" -ef "$DELEG_REPO_URL/skills/deleg/SKILL.md" ]; ok "usa o próprio clone"
