$ErrorActionPreference = 'Stop'
$skill = Join-Path $env:USERPROFILE '.codex/skills/mesh-homework'
New-Item -ItemType Directory -Force (Join-Path $skill 'scripts') | Out-Null
Copy-Item (Join-Path $PSScriptRoot 'mesh-homework/SKILL.md') $skill
Copy-Item (Join-Path $PSScriptRoot 'mesh-homework/scripts/homework.py') (Join-Path $skill 'scripts')
py -3 -c "import sys; sys.exit(sys.version_info < (3, 11))"
if ($LASTEXITCODE -ne 0) { throw 'Install Python 3.11 or newer first.' }
py -3 -m venv (Join-Path $skill '.venv')
if ($LASTEXITCODE -ne 0) { throw 'Could not create the Python environment.' }
& (Join-Path $skill '.venv/Scripts/python.exe') -m pip install 'mosdiary==0.3.2' tzdata
if ($LASTEXITCODE -ne 0) { throw 'Could not install dependencies.' }
