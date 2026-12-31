# Testa o install.ps1 em pastas temporarias, clonando este repositorio local.
$ErrorActionPreference = 'Stop'
$here = Split-Path $PSScriptRoot
$tmp = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid())
$origin = Join-Path $tmp 'origin'
$env:DELEG_REPO_URL = $origin
$env:DELEG_HOME = Join-Path $tmp 'clone'
$env:CLAUDE_CONFIG_DIR = Join-Path $tmp 'config'
$skills = Join-Path $env:CLAUDE_CONFIG_DIR 'skills'
$link = Join-Path $skills 'deleg'
$yaml = Join-Path $link 'orchestration.yaml'
$originYaml = Join-Path $origin 'skills\deleg\orchestration.yaml'
New-Item -ItemType Directory -Path $origin, $skills | Out-Null
Copy-Item -Recurse "$here\install.ps1", "$here\install.sh", "$here\skills" $origin
function Commit($m) { git -C $origin add -A; git -C $origin -c user.name=t -c user.email=t@example.invalid commit -qm $m }
function Assert($cond, $name) { if (-not $cond) { throw "FALHOU: $name" }; Write-Host "ok: $name" }
function Fails($block) { try { & $block; $false } catch { Write-Host "  (esperado) $_"; $true } }
# Como em `irm ... | iex`: o texto e avaliado, sem arquivo de origem.
$text = [IO.File]::ReadAllText("$here\install.ps1")
function Piped { Push-Location $tmp; try { Invoke-Expression $text } finally { Pop-Location } }

git -C $origin init -q
git -C $origin config core.autocrlf false
Commit 1

$gone = Join-Path $tmp 'sumiu'
New-Item -ItemType Directory $gone | Out-Null
New-Item -ItemType Junction -Path $link -Target $gone | Out-Null
[IO.Directory]::Delete($gone)
Piped
Assert (Test-Path "$link\SKILL.md") 'instala e troca link quebrado'

python -I -S "$link\scripts\orchestrate.py" --project $link check | Out-Null
Assert ($LASTEXITCODE -eq 0) 'funciona sem pacotes do sistema'

Add-Content $originYaml '# novo'; Commit 2
Piped
Assert (Select-String -Quiet '# novo' $yaml) 'atualiza'

Add-Content $yaml '# local'
Add-Content $originYaml '# remoto'; Commit 3
Assert (Fails { Piped }) 'recusa atualizar com conflito'
Assert (Select-String -Quiet '# local' $yaml) 'nao sobrescreve edicao local'

& "$env:DELEG_HOME\install.ps1" -Uninstall
Assert (-not (Test-Path $link)) 'desinstala'
Assert (Test-Path "$env:DELEG_HOME\skills\deleg\SKILL.md") 'mantem o clone'

New-Item -ItemType Directory $link | Out-Null
Set-Content "$link\x" 'meu'
Assert (Fails { Piped }) 'recusa pasta real'
Assert (Test-Path "$link\x") 'preserva pasta real'

Remove-Item -Recurse $link
& "$origin\install.ps1"
Assert ((Get-Item $link).Target -contains "$origin\skills\deleg") 'usa o proprio clone'
exit 0
