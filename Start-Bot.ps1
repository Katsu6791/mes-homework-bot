$meshPython = Join-Path $env:USERPROFILE '.codex/skills/mesh-homework/.venv/Scripts/python.exe'
& $meshPython -X utf8 -u (Join-Path $PSScriptRoot 'telegram_homework.py')
