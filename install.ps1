param([string]$NpmCli)
$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    $Python = Join-Path $PSScriptRoot 'backend/.venv/Scripts/python.exe'
    if (-not (Test-Path -LiteralPath $Python)) {
        python -m venv backend/.venv
        if ($LASTEXITCODE -ne 0) { throw '需要安装 Python 3.12（64 位）并加入 PATH。' }
    }
    & $Python -m pip install -r backend/requirements.lock.txt
    if ($LASTEXITCODE -ne 0) { throw 'Python 依赖安装失败。' }
    Push-Location frontend
    try {
        if ($NpmCli) { node $NpmCli ci --registry=https://registry.npmjs.org }
        else { npm ci --registry=https://registry.npmjs.org }
        if ($LASTEXITCODE -ne 0) { throw '前端依赖安装失败；需要 Node 24 LTS 和 npm。' }
        if ($NpmCli) { node $NpmCli run build }
        else { npm run build }
        if ($LASTEXITCODE -ne 0) { throw '前端构建失败。' }
    } finally { Pop-Location }
    Write-Output '安装完成。运行 .\service.ps1 start 启动本机服务。'
} finally { Pop-Location }
