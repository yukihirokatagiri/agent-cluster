[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)][string]$AgentPath,
    [Parameter(Mandatory)][string]$ConfigPath,
    [ValidatePattern('^[a-zA-Z0-9 _-]{1,64}$')][string]$TaskName = 'AgentCluster Agent'
)

$ErrorActionPreference = 'Stop'
$agent = Get-Item -LiteralPath $AgentPath
$config = Get-Item -LiteralPath $ConfigPath
if ($agent.PSIsContainer -or $agent.Extension -ine '.exe' -or $config.PSIsContainer) {
    throw 'Specify the installed Agent executable and a configuration file.'
}

$description = 'AgentCluster reporting agent (per-user logon)'
$existing = Get-ScheduledTask -TaskPath '\' -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existing -and $existing.Description -ne $description) {
    throw "The task name already belongs to another scheduled task: $TaskName"
}

$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $agent.FullName -Argument ('--config "{0}"' -f $config.FullName) -WorkingDirectory $config.DirectoryName
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $identity
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
$policy = @{
    ExecutionTimeLimit = [TimeSpan]::Zero
    MultipleInstances = 'IgnoreNew'
    RestartCount = 3
    RestartInterval = New-TimeSpan -Minutes 1
    AllowStartIfOnBatteries = $true
    DontStopIfGoingOnBatteries = $true
    StartWhenAvailable = $true
}
$settings = New-ScheduledTaskSettingsSet @policy

if ($PSCmdlet.ShouldProcess("$TaskName for $identity", 'Register AgentCluster logon task')) {
    $definition = @{
        TaskPath = '\'
        TaskName = $TaskName
        Description = $description
        Action = $action
        Trigger = $trigger
        Principal = $principal
        Settings = $settings
    }
    Register-ScheduledTask @definition -Force
}
