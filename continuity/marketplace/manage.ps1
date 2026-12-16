[CmdletBinding()]
param(
    [ValidateSet('Install','Status','Uninstall','Threshold')]
    [string]$Action = 'Status',
    [ValidateRange(1,10000)]
    [int]$Count = 12
)
$ErrorActionPreference = 'Stop'
$pkg = Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1
if (-not $pkg) { throw 'Codex Desktop was not found in the current Windows account.' }
$codexBinary = Join-Path $pkg.InstallLocation 'app/resources/codex.exe'
$launcher = (Get-Command py.exe -CommandType Application).Source
$market = 'local-continuity'
$plugin = 'continuity@local-continuity'
$root = (Resolve-Path -LiteralPath $PSScriptRoot).Path

function Read-CodexJson([string[]]$Arguments) {
    $lines = & $codexBinary @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Codex operation failed: $($Arguments -join ' ')" }
    return (($lines -join [Environment]::NewLine) | ConvertFrom-Json)
}

function Get-Source {
    $list = Read-CodexJson @('plugin','marketplace','list','--json')
    return @($list.marketplaces | Where-Object name -eq $market)[0]
}

$registered = Get-Source
if ($registered -and ([IO.Path]::GetFullPath($registered.root).Replace('\\?\','') -ne $root)) {
    throw "The name $market is already registered from another directory: $($registered.root)"
}
switch ($Action) {
    'Install' {
        & $launcher -3 -B -I -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)'
        if ($LASTEXITCODE -ne 0) { throw 'Python 3.10+ and the Windows py launcher are required.' }
        if (-not $registered) { $null = Read-CodexJson @('plugin','marketplace','add',$root,'--json') }
        $install = Read-CodexJson @('plugin','add',$plugin,'--json')
        $install | Select-Object pluginId,version,installedPath | Format-List
    }
    'Uninstall' {
        if ($registered) {
            $list = Read-CodexJson @('plugin','list','--marketplace',$market,'--json')
            if ($list.installed | Where-Object pluginId -eq $plugin) {
                $null = Read-CodexJson @('plugin','remove',$plugin,'--json')
            }
        }
        Write-Output 'Removed the handoff plugin. Other plugins, marketplace registration and local records are retained.'
        return
    }
    'Threshold' {
        & $launcher -3 -B -I -X utf8 (Join-Path $root 'plugins/continuity/scripts/continuity.py') threshold $Count
        exit $LASTEXITCODE
    }
}
if ($registered -or $Action -eq 'Install') {
    $state = Read-CodexJson @('plugin','list','--marketplace',$market,'--available','--json')
    $state.installed | Select-Object pluginId,installed,enabled,version | Format-Table -AutoSize
    & $launcher -3 -B -I -X utf8 (Join-Path $root 'check-hooks.py') $codexBinary $root
    if ($LASTEXITCODE -ne 0) { throw 'Could not verify hook discovery with this desktop backend.' }
} else {
    Write-Output 'Not registered.'
}
