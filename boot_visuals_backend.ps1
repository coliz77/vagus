param(
    [ValidateSet('query','hide','clear','show')][string]$Action='query',
    [string]$Identifier='{current}'
)
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false)
function Read-VisualState {
    param([string]$Target)
    if ($Target -ne '{current}' -and $Target -notmatch '^\{[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\}$') {throw 'Invalid Windows loader identifier'}
    $entryText=@(& "$env:SystemRoot\System32\bcdedit.exe" /enum $Target /v 2>&1) -join "`n"
    if ($LASTEXITCODE -ne 0) {throw 'Cannot read Windows loader BCD entry'}
    $foundId=[regex]::Match($entryText,'\{[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\}')
    if (-not $foundId.Success -or $entryText -notmatch '(?im)^path\s+\\WINDOWS\\system32\\winload\.efi\s*$' -or $entryText -notmatch '(?im)^systemroot\s+\\WINDOWS\s*$' -or $entryText -match '(?im)^winpe\s+') {throw 'BCD entry is not a normal Windows EFI loader'}
    $guid=$foundId.Value.ToLowerInvariant()
    $key=[Microsoft.Win32.Registry]::LocalMachine.OpenSubKey("BCD00000000\Objects\$guid\Elements\1600006c")
    $present=$false
    $value=$null
    if ($null -ne $key) {
        try {
            $raw=$key.GetValue('Element',$null)
            if ($null -ne $raw) {
                if ($raw -isnot [byte[]] -or $raw.Length -lt 1 -or $raw.Length -gt 8 -or $raw[0] -gt 1) {throw 'Unexpected bootuxdisabled element format'}
                for ($i=1;$i -lt $raw.Length;$i++) {if ($raw[$i] -ne 0) {throw 'Unexpected bootuxdisabled element bytes'}}
                $present=$true
                $value=($raw[0] -eq 1)
            }
        } finally {$key.Dispose()}
    }
    return [pscustomobject]@{identifier=$guid;present=$present;value=$value;scope='Windows loader only';element='bootuxdisabled'}
}
try {
    $state=Read-VisualState $Identifier
    if ($Action -ne 'query') {
        if ($Action -eq 'clear') {
            if ($state.present) {& "$env:SystemRoot\System32\bcdedit.exe" /deletevalue $state.identifier bootuxdisabled 2>&1 | Out-Null; if ($LASTEXITCODE -ne 0) {throw 'BCD bootuxdisabled removal failed'}}
        } else {
            $bootUiValue=if ($Action -eq 'hide') {'on'} else {'off'}
            & "$env:SystemRoot\System32\bcdedit.exe" /set $state.identifier bootuxdisabled $bootUiValue 2>&1 | Out-Null
            if ($LASTEXITCODE -ne 0) {throw 'BCD bootuxdisabled write rejected'}
        }
        $state=Read-VisualState $state.identifier
        if (($Action -eq 'clear' -and $state.present) -or ($Action -eq 'hide' -and (-not $state.present -or -not $state.value)) -or ($Action -eq 'show' -and (-not $state.present -or $state.value))) {throw 'BCD bootuxdisabled readback mismatch'}
    }
    $state | ConvertTo-Json -Compress
} catch {
    @{error=$_.Exception.Message} | ConvertTo-Json -Compress
    exit 1
}
