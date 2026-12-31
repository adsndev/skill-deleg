# Instala ou atualiza a skill /deleg no Windows. Uso: install.ps1 [-Uninstall]
# Sem acentos nas mensagens: o PowerShell 5.1 le arquivos sem BOM como ANSI.
param([switch]$Uninstall)

& {
    param($Uninstall, $ScriptRoot)
    $ErrorActionPreference = 'Stop'

    $repo = if ($env:DELEG_REPO_URL) { $env:DELEG_REPO_URL } else { 'https://github.com/adsndev/skill-deleg.git' }
    $homeDir = if ($env:DELEG_HOME) { $env:DELEG_HOME } else { Join-Path $env:LOCALAPPDATA 'skill-deleg' }
    $config = if ($env:CLAUDE_CONFIG_DIR) { $env:CLAUDE_CONFIG_DIR } else { Join-Path $env:USERPROFILE '.claude' }
    $skills = Join-Path $config 'skills'
    $link = Join-Path $skills 'deleg'

    $current = Get-Item -LiteralPath $link -Force -ErrorAction SilentlyContinue
    $isLink = $current -and ($current.Attributes -band [IO.FileAttributes]::ReparsePoint)
    if ($current -and -not $isLink) {
        throw "$link ja existe e nao e um link; nada foi alterado. Mova ou apague essa pasta e tente de novo."
    }

    if ($Uninstall) {
        if ($isLink) {
            [IO.Directory]::Delete($link)  # so o link; o destino fica
            Write-Host "Removido: $link (o codigo e as tasks dos projetos foram mantidos)"
        } else {
            Write-Host "A skill nao esta instalada em $link"
        }
        return
    }

    # Executa cada candidato: o python3 da Microsoft Store pode ser so um atalho para a loja.
    $python = $null
    foreach ($name in 'python3', 'python', 'py') {
        if (-not (Get-Command $name -CommandType Application -ErrorAction SilentlyContinue)) { continue }
        try { $ok = & $name -c 'import sys; print(sys.version_info >= (3, 10))' } catch { $ok = '' }
        if ("$ok".Trim() -eq 'True') { $python = $name; break }
    }
    if (-not $python) { throw 'Python 3.10 ou mais novo nao encontrado. Instale com: winget install Python.Python.3.13' }

    # Dentro de um clone, usa o proprio clone; via irm, nao ha pasta de origem.
    if ($ScriptRoot -and (Test-Path -LiteralPath (Join-Path $ScriptRoot 'skills\deleg\SKILL.md'))) {
        $root = $ScriptRoot
    } else {
        $root = $homeDir
        if (-not (Get-Command git -ErrorAction SilentlyContinue)) { throw 'git nao encontrado. Instale com: winget install Git.Git' }
        if (Test-Path -LiteralPath (Join-Path $root '.git')) {
            Write-Host "Atualizando $root"
            git -C $root pull --ff-only --quiet
            if ($LASTEXITCODE) { throw "Nao foi possivel atualizar $root; se voce editou arquivos la, veja: git -C `"$root`" status" }
        } elseif (Test-Path -LiteralPath $root) {
            throw "$root ja existe e nao e um clone deste repositorio"
        } else {
            Write-Host "Baixando para $root"
            git clone --quiet $repo $root
            if ($LASTEXITCODE) { throw 'git clone falhou' }
        }
    }

    $target = Join-Path $root 'skills\deleg'
    & $python (Join-Path $target 'scripts\orchestrate.py') --project $target check | Out-Null
    if ($LASTEXITCODE) { throw 'A verificacao da skill falhou; o link nao foi alterado' }

    New-Item -ItemType Directory -Force -Path $skills | Out-Null
    if ($isLink) { [IO.Directory]::Delete($link) }
    New-Item -ItemType Junction -Path $link -Target $target | Out-Null  # nao exige administrador
    Write-Host "Pronto: $link -> $target"
    if (-not (Get-Command claude -ErrorAction SilentlyContinue)) {
        Write-Warning 'o comando claude nao esta no PATH; a skill precisa dele'
    }
    Write-Host 'Abra uma nova sessao do Claude Code e use /deleg'
} $Uninstall $PSScriptRoot
