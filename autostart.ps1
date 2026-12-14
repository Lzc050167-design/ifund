# Windows starts a foreground supervisor; the project handles abnormal child exits.
[CmdletBinding()]
param(
    [ValidateSet('export', 'install', 'status', 'start', 'enable', 'disable', 'uninstall')]
    [string]$Action = 'status',
    [ValidatePattern('^iFund-[A-Za-z0-9._-]{1,80}$')]
    [string]$TaskName = 'iFund-Local',
    [ValidateRange(1, 65535)]
    [int]$Port = 8000
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$ProjectRoot = [IO.Path]::GetFullPath($PSScriptRoot)
$Backend = Join-Path $ProjectRoot 'backend'
$Python = Join-Path $Backend '.venv\Scripts\python.exe'
$OwnerMarker = "iFund local autostart v1 | $ProjectRoot"
$Identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$Scheduler = New-Object -ComObject 'Schedule.Service'
$Scheduler.Connect()
$Folder = $Scheduler.GetFolder('\')

function Get-ManagedTask {
    try { $task = $Folder.GetTask($TaskName) }
    catch {
        $cause = $_.Exception
        while ($cause.InnerException) { $cause = $cause.InnerException }
        if ($cause.HResult -eq -2147024894) { return $null } # ERROR_FILE_NOT_FOUND only
        throw
    }
    $definition = $task.Definition
    if ($definition.RegistrationInfo.Description -ne $OwnerMarker -or
        $definition.Actions.Count -ne 1 -or
        $definition.Actions.Item(1).Path -ne $Python -or
        $definition.Actions.Item(1).WorkingDirectory -ne $Backend) {
        throw "Task '$TaskName' belongs to another project or was changed. It was not modified."
    }
    return $task
}

function New-BootDefinition {
    foreach ($required in @($Python, (Join-Path $Backend 'app\service_supervisor.py'),
                           (Join-Path $Backend 'static\index.html'))) {
        if (-not (Test-Path -LiteralPath $required -PathType Leaf)) {
            throw "Required project file is missing: $required"
        }
    }
    $definition = $Scheduler.NewTask(0)
    $definition.RegistrationInfo.Author = 'iFund'
    $definition.RegistrationInfo.Description = $OwnerMarker
    $definition.Principal.Id = 'iFundUser'
    $definition.Principal.UserId = $Identity.User.Value
    $definition.Principal.LogonType = 2 # TASK_LOGON_S4U; no stored password, no interactive logon required
    $definition.Principal.RunLevel = 0 # TASK_RUNLEVEL_LUA
    $trigger = $definition.Triggers.Create(8) # TASK_TRIGGER_BOOT
    $trigger.Enabled = $true
    $trigger.Delay = 'PT30S'
    $definition.Actions.Context = 'iFundUser'
    $exec = $definition.Actions.Create(0) # TASK_ACTION_EXEC
    $exec.Path = $Python
    $exec.Arguments = "-X utf8 -m app.service_supervisor --port $Port"
    $exec.WorkingDirectory = $Backend
    $settings = $definition.Settings
    $settings.Enabled = $true
    $settings.AllowDemandStart = $true
    $settings.StartWhenAvailable = $true
    $settings.MultipleInstances = 2 # TASK_INSTANCES_IGNORE_NEW
    $settings.ExecutionTimeLimit = 'PT0S'
    $settings.DisallowStartIfOnBatteries = $false
    $settings.StopIfGoingOnBatteries = $false
    $settings.RunOnlyIfNetworkAvailable = $false
    return $definition
}

function Get-Readiness([int]$ServicePort) {
    $request = [Net.WebRequest]::Create("http://127.0.0.1:$ServicePort/api/ready")
    $request.Proxy = $null
    $request.Timeout = 2000
    try {
        $response = $request.GetResponse()
        try {
            $reader = New-Object IO.StreamReader($response.GetResponseStream())
            try { return ($reader.ReadToEnd() | ConvertFrom-Json) }
            finally { $reader.Dispose() }
        } finally { $response.Dispose() }
    } catch [Net.WebException] { return $null }
}

if ($Action -eq 'export') {
    (New-BootDefinition).XmlText
    return
}
$Task = Get-ManagedTask
if ($Action -eq 'install') {
    $principal = New-Object Security.Principal.WindowsPrincipal($Identity)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Open PowerShell as administrator, using your normal Windows account, then run install again.'
    }
    $definition = New-BootDefinition
    # TASK_CREATE_OR_UPDATE = 6. Ownership is checked before any replacement.
    $Task = $Folder.RegisterTaskDefinition($TaskName, $definition, 6, $Identity.User.Value, $null, 2, $null)
    Write-Output "Installed $TaskName. Boot delay: 30 seconds. Run 'autostart.ps1 start' after stopping any manual instance."
    return
}
if ($Action -eq 'status') {
    if (-not $Task) {
        @{ task_name = $TaskName; installed = $false } | ConvertTo-Json
        return
    }
    $definition = $Task.Definition
    $states = @('Unknown', 'Disabled', 'Queued', 'Ready', 'Running')
    [ordered]@{
        task_name = $TaskName
        installed = $true
        enabled = $Task.Enabled
        state = $states[[int]$Task.State]
        user_id = $definition.Principal.UserId
        logon_type = @('None', 'Password', 'S4U', 'Interactive', 'Group', 'ServiceAccount')[[int]$definition.Principal.LogonType]
        run_level = $definition.Principal.RunLevel
        boot_delay = $definition.Triggers.Item(1).Delay
        recovery_owner = 'app.service_supervisor'
        restart_interval_seconds = 60
        restart_count = 3
        execution_time_limit = $definition.Settings.ExecutionTimeLimit
        executable = $definition.Actions.Item(1).Path
        arguments = $definition.Actions.Item(1).Arguments
        working_directory = $definition.Actions.Item(1).WorkingDirectory
        last_run = $Task.LastRunTime.ToString('o')
        last_result = $Task.LastTaskResult
        last_result_hex = ('0x{0:X8}' -f ([long]$Task.LastTaskResult -band 0xFFFFFFFFL))
    } | ConvertTo-Json
    return
}
if (-not $Task) {
    if ($Action -eq 'uninstall' -or $Action -eq 'disable') { Write-Output 'Task is not installed.'; return }
    throw 'Task is not installed. Run autostart.ps1 install first.'
}
switch ($Action) {
    'enable' { $Task.Enabled = $true; Write-Output 'Boot startup enabled; the current service was not restarted.' }
    'disable' { $Task.Enabled = $false; Write-Output 'Boot startup disabled; the current service was not stopped.' }
    'uninstall' {
        if ($Task.State -eq 4 -or $Task.State -eq 2) {
            throw 'Service task is active. Run service.ps1 stop and wait for it to exit before uninstalling.'
        }
        $Folder.DeleteTask($TaskName, 0)
        Write-Output 'Boot startup uninstalled. Project files and data were retained.'
    }
    'start' {
        if (-not $Task.Enabled) { throw 'Task is disabled. Run autostart.ps1 enable first.' }
        $taskArguments = $Task.Definition.Actions.Item(1).Arguments
        if ($taskArguments -notmatch '--port (\d+)$') { throw 'Unexpected task command; reinstall the task.' }
        $servicePort = [int]$Matches[1]
        if ($Task.State -ne 4 -and $Task.State -ne 2) {
            if (Get-Readiness $servicePort) {
                throw 'A manual service is already listening. Run service.ps1 stop, then autostart.ps1 start.'
            }
            $Task.Run($null) | Out-Null
        }
        $deadline = [DateTime]::UtcNow.AddSeconds(40)
        do {
            $current = Get-ManagedTask
            $ready = Get-Readiness $servicePort
            if ($current.State -eq 4 -and $ready -and $ready.status -eq 'ready') {
                Write-Output "Ready: http://127.0.0.1:$servicePort (scheduled task $TaskName)"
                return
            }
            Start-Sleep -Milliseconds 500
        } while ([DateTime]::UtcNow -lt $deadline)
        throw 'Scheduled service did not become ready. Check autostart.ps1 status and backend/runtime/server.log.'
    }
}
