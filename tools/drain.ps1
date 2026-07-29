<#
.SYNOPSIS
    Pull recorder tape from the box to this machine, into a fresh timestamped folder.

.DESCRIPTION
    Copies only the recorder's own output (convergence_*.jsonl). That matters: on a box
    that also runs an executor, a naive "grab everything in data/ modified recently"
    re-copies multi-hundred-megabyte executor logs on every run — measured at 1.4 GB per
    pull, ~5.6 GB/day, when the recorder tape itself is ~215 MB of it.

    Never overwrites a previous pull. Requires the SSH key in ssh-agent; BatchMode makes
    it fail fast rather than hang on a passphrase prompt.

    tar exiting 1 ("file changed as we read it") is EXPECTED on a live tape and treated
    as success. Only exit >= 2 is a real failure.

.PARAMETER Server
    user@host of the box, e.g. root@203.0.113.10

.PARAMETER RemoteDir
    Project directory on the box (contains data/).

.PARAMETER Dest
    Local root for pulls. A drain_<timestamp> folder is created inside it.

.PARAMETER Days
    Only pull files modified within this many days.

.PARAMETER KeepDrains
    Delete all but the newest N pulls after a successful run. 0 = keep everything.

.EXAMPLE
    .\drain.ps1 -Server root@203.0.113.10
    .\drain.ps1 -Server root@203.0.113.10 -Days 1 -KeepDrains 8
#>
param(
    [Parameter(Mandatory = $true)][string]$Server,
    [string]$RemoteDir = '~/moondev-recorder',
    [string]$Dest      = "$HOME\Desktop\recorder-data",
    [string]$KeyPath   = "$HOME\.ssh\id_ed25519",
    [int]$Days         = 3,
    [int]$KeepDrains   = 0
)

$ErrorActionPreference = 'Stop'
$log   = Join-Path $Dest 'drain.log'
$stamp = Get-Date -Format yyyyMMdd_HHmm
$dst   = Join-Path $Dest "drain_$stamp"

try {
    New-Item -ItemType Directory -Force -Path $dst | Out-Null

    # -name limits the pull to recorder output. Add -o -name 'summary_*.jsonl' etc.
    # if you add other recorder families later.
    $remote = "cd $RemoteDir && find data -type f -name 'convergence_*.jsonl' -mtime -$Days " +
              "-print0 | tar czf /tmp/drain.tgz --null -T - --warning=no-file-changed; " +
              'ec=$?; [ $ec -le 1 ]'

    ssh -i $KeyPath -o BatchMode=yes $Server $remote
    if ($LASTEXITCODE -ne 0) { throw "ssh/tar failed ($LASTEXITCODE)" }

    scp -i $KeyPath -o BatchMode=yes "${Server}:/tmp/drain.tgz" "$dst\"
    if ($LASTEXITCODE -ne 0) { throw "scp failed ($LASTEXITCODE)" }

    tar xzf "$dst\drain.tgz" -C $dst
    if ($LASTEXITCODE -gt 1) { throw "extract failed ($LASTEXITCODE)" }
    Remove-Item "$dst\drain.tgz"

    $files = Get-ChildItem "$dst\data" -File
    $mb    = [math]::Round(($files | Measure-Object Length -Sum).Sum / 1MB, 1)
    "$(Get-Date -Format s) OK   -> drain_$stamp ($($files.Count) files, $mb MB)" |
        Add-Content $log

    if ($KeepDrains -gt 0) {
        Get-ChildItem $Dest -Directory -Filter 'drain_*' |
            Sort-Object Name -Descending |
            Select-Object -Skip $KeepDrains |
            ForEach-Object {
                Remove-Item $_.FullName -Recurse -Force
                "$(Get-Date -Format s) PRUNE-> $($_.Name)" | Add-Content $log
            }
    }

    Write-Host "drain_$stamp : $($files.Count) files, $mb MB"
    Write-Host "audit it:  python3 tools\tape_health.py $dst\data\convergence_*.jsonl"
}
catch {
    "$(Get-Date -Format s) FAIL -> drain_$stamp : $_" | Add-Content $log
    exit 1
}
