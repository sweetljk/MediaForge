$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
& .\.venv\Scripts\python.exe scripts/package_portable.py
if ($LASTEXITCODE -ne 0) { throw '完整便携版构建失败，请检查输出。' }
Write-Host '便携包与校验文件已生成到 release 目录。'
