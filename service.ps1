param(
    [ValidateSet('start', 'stop', 'status', 'restart', 'backup', 'restore')]
    [string]$Action = 'status',
    [string]$Source,
    [int]$Port = 8000
)
$ErrorActionPreference = 'Stop'
$Backend = Join-Path $PSScriptRoot 'backend'
$Python = Join-Path $Backend '.venv/Scripts/python.exe'
$Runtime = if ($env:IFUND_RUNTIME_DIR) { $env:IFUND_RUNTIME_DIR } else { Join-Path $Backend 'runtime' }
if (-not (Test-Path -LiteralPath $Python)) { throw '请先运行 install.ps1 安装依赖。' }
New-Item -ItemType Directory -Path $Runtime -Force | Out-Null
$env:PYTHONUTF8 = '1'
function Get-Readiness([string]$Url) {
    $webRequest = [System.Net.WebRequest]::Create("$Url/api/ready")
    $webRequest.Proxy = $null
    $webRequest.Timeout = 2500
    $response = $webRequest.GetResponse()
    try {
        $reader = New-Object System.IO.StreamReader($response.GetResponseStream())
        try { return ($reader.ReadToEnd() | ConvertFrom-Json) }
        finally { $reader.Dispose() }
    } finally { $response.Dispose() }
}
Push-Location -LiteralPath $Backend
try {
    if ($Action -eq 'stop' -or $Action -eq 'restart') {
        & $Python -m app.local_service stop
        if ($LASTEXITCODE -ne 0) { throw '停止失败，未继续启动' }
    }
    if ($Action -eq 'start' -or $Action -eq 'restart') {
        $recordPath = Join-Path $Runtime 'server.json'
        if (Test-Path -LiteralPath $recordPath) {
            $record = Get-Content -LiteralPath $recordPath -Raw | ConvertFrom-Json
            try {
                $existing = Get-Readiness $record.url
                if ($existing.status -eq 'ready' -and $existing.pid -eq $record.pid) {
                    Write-Output "服务已运行：$($record.url)"
                    return
                }
            } catch { }
        }
        $arguments = @('-m', 'app.local_service', 'serve', '--port', $Port)
        $launchToken = [guid]::NewGuid().ToString('N')
        $previousToken = $env:IFUND_START_TOKEN
        try {
            $env:IFUND_START_TOKEN = $launchToken
            $process = Start-Process -FilePath $Python -ArgumentList $arguments -WorkingDirectory $Backend -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $Runtime 'launcher.out.log') -RedirectStandardError (Join-Path $Runtime 'launcher.err.log')
        } finally { $env:IFUND_START_TOKEN = $previousToken }
        for ($attempt = 0; $attempt -lt 30; $attempt++) {
            Start-Sleep -Milliseconds 500
            $process.Refresh()
            if ($process.HasExited) {
                Get-Content -LiteralPath (Join-Path $Runtime 'launcher.err.log') -Tail 12
                throw '启动失败或已有实例；请执行 status 查看。'
            }
            try {
                $ready = Get-Readiness "http://127.0.0.1:$Port"
                $startedRecord = Get-Content -LiteralPath $recordPath -Raw | ConvertFrom-Json
                if ($ready.status -eq 'ready' -and $ready.pid -eq $startedRecord.pid -and $startedRecord.instance -eq $launchToken) {
                    Write-Output "已启动：http://127.0.0.1:$Port"
                    return
                }
            } catch { }
        }
        throw '服务尚未就绪，请查看 backend/runtime/server.log'
    }
    elseif ($Action -eq 'status') {
        & $Python -m app.local_service status
        try { Get-Readiness "http://127.0.0.1:$Port" | ConvertTo-Json -Depth 5 }
        catch { Write-Output '服务未就绪或未启动'; exit 1 }
    }
    elseif ($Action -eq 'restore') {
        if (-not $Source) { throw 'restore 需要 -Source 已验证备份路径' }
        & $Python -m app.local_service restore --source $Source
        if ($LASTEXITCODE -ne 0) { throw '恢复失败，详见上述错误' }
    }
    elseif ($Action -eq 'backup') {
        & $Python -m app.local_service backup
        if ($LASTEXITCODE -ne 0) { throw '备份失败，原有备份保留' }
    }
} finally { Pop-Location }
