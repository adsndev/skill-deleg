#!/usr/bin/env bash
# Instala ou atualiza a skill /deleg no Linux e no macOS. Uso: install.sh [--uninstall]
set -euo pipefail

main() {
  local repo="${DELEG_REPO_URL:-https://github.com/adsndev/skill-deleg.git}"
  local home_dir="${DELEG_HOME:-${XDG_DATA_HOME:-$HOME/.local/share}/skill-deleg}"
  local link="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/deleg"
  local source="${BASH_SOURCE[0]:-}" root=""

  case "${1:-}" in
    "") ;;
    --uninstall)
      if [ -L "$link" ]; then
        rm "$link"
        echo "Removido: $link (o código e as tasks dos projetos foram mantidos)"
      elif [ -e "$link" ]; then
        fail "$link não é um link criado por este instalador; nada foi removido"
      else
        echo "A skill não está instalada em $link"
      fi
      return ;;
    *) fail "opção desconhecida: $1 (use --uninstall ou nenhuma)" ;;
  esac

  command -v python3 >/dev/null || fail "python3 não encontrado; instale o Python 3.10 ou mais novo"
  python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' ||
    fail "é preciso Python 3.10 ou mais novo; encontrado: $(python3 --version 2>&1)"
  if [ -e "$link" ] && [ ! -L "$link" ]; then
    fail "$link já existe e não é um link; mova ou apague essa pasta e tente de novo"
  fi

  # Dentro de um clone, usa o próprio clone; via curl, não há arquivo de origem.
  if [ -n "$source" ] && [ -f "$source" ]; then
    root="$(cd "$(dirname "$source")" && pwd -P)"
    [ -f "$root/skills/deleg/SKILL.md" ] || root=""
  fi
  if [ -z "$root" ]; then
    root="$home_dir"
    command -v git >/dev/null || fail "git não encontrado"
    if [ -d "$root/.git" ]; then
      echo "Atualizando $root"
      git -C "$root" pull --ff-only --quiet ||
        fail "não foi possível atualizar $root; se você editou arquivos lá, veja: git -C \"$root\" status"
    elif [ -e "$root" ]; then
      fail "$root já existe e não é um clone deste repositório"
    else
      echo "Baixando para $root"
      git clone --quiet "$repo" "$root"
    fi
  fi

  python3 "$root/skills/deleg/scripts/orchestrate.py" --project "$root/skills/deleg" check >/dev/null ||
    fail "a verificação da skill falhou; o link não foi alterado"
  mkdir -p "$(dirname "$link")"
  if [ -L "$link" ]; then rm "$link"; fi
  ln -s "$root/skills/deleg" "$link"
  echo "Pronto: $link -> $root/skills/deleg"
  command -v claude >/dev/null || echo "aviso: o comando claude não está no PATH; a skill precisa dele" >&2
  echo "Abra uma nova sessão do Claude Code e use /deleg"
}

fail() {
  echo "erro: $*" >&2
  exit 1
}

main "$@"
