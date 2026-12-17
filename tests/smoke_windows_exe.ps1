# Does a built HydraTorrent.exe install, start, answer and uninstall? Installs Hydra for the
# current user, so run it on a throwaway machine (GitHub's, or a VM), not your own.
#   powershell -ExecutionPolicy Bypass -File tests\smoke_windows_exe.ps1 HydraTorrent.exe 1.5.3
param([Parameter(Mandatory)][string]$Exe, [Parameter(Mandatory)][string]$Version)
$ErrorActionPreference = 'Stop'
$Exe = (Resolve-Path $Exe).Path
$installed = Join-Path $env:LOCALAPPDATA 'HydraTorrent\HydraTorrent.exe'
$runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'

function Assert($ok, $what) { if ($ok) { "ok    $what" } else { throw "FAILED: $what" } }
function Install-Silently { (Start-Process $Exe -ArgumentList '/S' -Wait -PassThru).ExitCode }
function Wait-Until($test, $seconds) { for ($i = 0; $i -lt $seconds; $i++) { if (& $test) { return $true }; Start-Sleep 1 }; $false }
function Test-StartsWithWindows { [bool](Get-ItemProperty $runKey -ErrorAction SilentlyContinue).HydraTorrent }

$info = (Get-Item $Exe).VersionInfo
Assert ($info.ProductVersion -eq $Version -and $info.ProductName -eq 'Hydra Torrent') "the exe says Hydra Torrent $Version"
Assert (-not (Get-Process HydraTorrent -ErrorAction SilentlyContinue)) 'Hydra is not running yet'

Assert ((Install-Silently) -eq 0) 'a silent install reports success'
Assert ((Get-FileHash $installed).Hash -eq (Get-FileHash $Exe).Hash) 'the installed exe is this one'
Assert (Test-Path (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Hydra Torrent.lnk')) 'there is a Start Menu entry'
Assert (-not (Get-Process HydraTorrent -ErrorAction SilentlyContinue)) 'it installs without starting Hydra'
$folder = Split-Path $installed
$entry = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\HydraTorrent'
Assert ((Get-ItemProperty $entry).DisplayVersion -eq $Version) 'it is in the list of apps'

$hydra = Start-Process $installed -PassThru
try {
    $answer = $null
    for ($i = 0; $i -lt 90 -and -not $answer; $i++) {
        Start-Sleep 2
        try { $answer = Invoke-WebRequest 'http://127.0.0.1:8765/ui' -UseBasicParsing -TimeoutSec 5 } catch { }
    }
    Assert ($answer -and $answer.StatusCode -eq 200 -and $answer.Content -match 'Hydra Torrent') 'Hydra starts and its page opens'
    Start-Sleep 15      # past the tray starting, which used to switch on starting with Windows
    Assert (-not (Test-StartsWithWindows)) 'it does not start with Windows without asking'
    Assert ((Install-Silently) -eq 2) 'a silent install while Hydra runs says so'

    # Downloads in the worst places: inside the app's own folder.
    New-Item -ItemType Directory -Force "$folder\downloads\A Film" | Out-Null
    Set-Content "$folder\downloads\A Film\film.mkv", "$folder\Loose Film.mkv" 'mine'
    if (-not (Test-Path $runKey)) { New-Item $runKey | Out-Null }     # some new users have none
    Set-ItemProperty $runKey HydraTorrent "`"$installed`""
    $line = (Get-ItemProperty $entry).QuietUninstallString
    $p = Start-Process $installed -ArgumentList ($line -replace '^"[^"]+"\s*', '') -Wait -PassThru
    Assert ($p.ExitCode -eq 0) 'uninstalling while Hydra runs reports success'
    Assert (-not (Test-Path $entry)) 'it is gone from the list of apps'
    Assert (-not (Test-StartsWithWindows)) 'it no longer starts with Windows'
    Assert (-not (Test-Path (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Hydra Torrent.lnk'))) 'the Start Menu entry is gone'
    Assert (Wait-Until { -not (Test-Path $installed) } 90) 'the exe is gone'
    Assert (-not (Get-Process HydraTorrent -ErrorAction SilentlyContinue)) 'Hydra is closed'
    Assert ((Get-Content "$folder\downloads\A Film\film.mkv") -eq 'mine' -and (Get-Content "$folder\Loose Film.mkv") -eq 'mine') 'the downloads are still there'
    Assert (Test-Path "$folder\hydra_config.json") 'the settings are still there'
} finally {
    # A onefile exe is two processes: the one started here and its child.
    Get-CimInstance Win32_Process -Filter "Name='HydraTorrent.exe'" |
        Where-Object { $_.ProcessId -eq $hydra.Id -or $_.ParentProcessId -eq $hydra.Id } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}
'All good.'
