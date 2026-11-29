[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidatePattern('^[A-Za-z0-9_][A-Za-z0-9_.@-]*$')]
    [string]$SshHost,

    [Parameter(Mandatory)]
    [ValidatePattern('^/[A-Za-z0-9._/-]+$')]
    [string]$OperatorConfig,

    [ValidatePattern('^/[A-Za-z0-9._/-]+$')]
    [string]$RemoteRuntime = '/opt/agentcluster/current-controller-runtime'
)

$settingsUrl = ssh.exe -o BatchMode=yes -o StrictHostKeyChecking=yes $SshHost env `
    "PYTHONPATH=$RemoteRuntime/packages" "$RemoteRuntime/python/bin/python3" `
    -m agentcluster.settings_session --config $OperatorConfig
if ($LASTEXITCODE -ne 0 -or $settingsUrl -isnot [string]) {
    throw 'Could not open settings over SSH.'
}
$uri = $null
if (-not [Uri]::TryCreate($settingsUrl, [UriKind]::Absolute, [ref]$uri) -or
    $uri.Scheme -ne 'https' -or $uri.UserInfo -or $uri.Fragment -cnotmatch '^#settings=[A-Za-z0-9_-]{43}$') {
    throw 'The Controller returned an invalid settings link.'
}
Start-Process $uri.AbsoluteUri
