<#
.SYNOPSIS
    Pull recorder tape from the box to this machine, into a fresh timestamped folder.

.DESCRIPTION
    Copies only the recorder's own output (convergence_*.jsonl). That matters: on a box
    that also runs an executor, a naive "grab everything in data/ modified recently"
    re-copies multi-hundred-megabyte executor logs on every run — measured at 1.5 GB per
    pull when the recorder tape itself is ~215 MB of it.

    Never overwrites a previous pull. Requires the SSH key in ssh-agent; BatchMode makes
    it fail fast rather than hang on a passphrase prompt.

    FAILURE HANDLING — read this before editing the remote command. An earlier version of
    this script silently delivered STALE data for 24 hours. Three things had to be true,
    and all three are now closed:

      1. The remote command was `cd $RemoteDir && find ... | tar ...; ec=$?; [ $ec -le 1 ]`.
         The `[ $ec -le 1 ]` exists to tolerate tar's exit 1 ("file changed as we read
         it"), which is normal on a live tape. But when `cd` failed, the && short-circuited
         and $? was cd's own exit 1 — which `[ $ec -le 1 ]` swallowed as success.
         Now: `cd ... || exit 9`, before tar is ever reached.
      2. tar writes /tmp/drain.tgz on the box, and scp copied whatever was there. With the
         build failing, that was the previous run's tarball — same bytes, every 6 hours.
         Now: the remote tarball is deleted FIRST, so a failed build delivers nothing.
      3. Nothing checked that what arrived was actually new.
         Now: -MaxAgeMinutes asserts the newest extracted file is recent, and a stale pull
         is logged as STALE and exits non-zero.

    Default RemoteDir is an ABSOLUTE path on purpose. `~` survived PowerShell quoting into
    the remote shell as a literal tilde inside quotes, which does not expand.

.PARAMETER Server        user@host of the box, e.g. root@203.0.113.10
.PARAMETER RemoteDir     Absolute project directory on the box (contains data/).
.PARAMETER Dest          Local root for pulls. A drain_<timestamp> folder is created in it.
.PARAMETER Days          Only pull files modified within this many days.
.PARAMETER KeepDrains    Delete all but the newest N pulls after a successful run. 0 = keep all.
.PARAMETER MaxAgeMinutes How stale the newest pulled file may be before the run is called
                         STALE and fails. 0 disables the check. Default 90 (the loggers
                         write every second, so anything older means the pull is not live).

.EXAMPLE
    .\drain.ps1 -Server root@203.0.113.10
    .\drain.ps1 -Server root@203.0.113.10 -Days 1 -KeepDrains 8
#>
param(
    [Parameter(Mandatory = $true)][string]$Server,
    [string]$RemoteDir     = '/root/moondev-5min-sniper',
    [string]$Dest          = "$HOME\Desktop\recorder-data",
    [string]$KeyPath       = "$HOME\.ssh\id_ed25519",
    [int]$Days             = 3,
    [int]$KeepDrains       = 0,
    [int]$MaxAgeMinutes    = 90
)

$ErrorActionPreference = 'Stop'
$log   = Join-Path $Dest 'drain.log'
$stamp = Get-Date -Format yyyyMMdd_HHmm
$dst   = Join-Path $Dest "drain_$stamp"

try {
    New-Item -ItemType Directory -Force -Path $dst | Out-Null

    # Build order matters: delete the old tarball, THEN cd, THEN tar. Each step exits with
    # its own code so the log names the actual failure instead of guessing.
    #   7 = could not remove the stale tarball   9 = remote dir missing
    #   8 = tarball built but empty              >1 = a genuine tar error
    $remote = "rm -f /tmp/drain.tgz || exit 7; " +
              "cd $RemoteDir || exit 9; " +
              "find data -type f -name 'convergence_*.jsonl' -mtime -$Days -print0 " +
              "| tar czf /tmp/drain.tgz --null -T - --warning=no-file-changed; " +
              'ec=$?; [ $ec -le 1 ] || exit $ec; [ -s /tmp/drain.tgz ] || exit 8'

    ssh -i $KeyPath -o BatchMode=yes $Server $remote
    if ($LASTEXITCODE -ne 0) {
        $why = switch ($LASTEXITCODE) {
            7 { "could not clear /tmp/drain.tgz on the box" }
            8 { "tar produced an empty archive — did the find match anything?" }
            9 { "remote dir not found: $RemoteDir" }
            default { "tar failed ($LASTEXITCODE)" }
        }
        throw "remote build failed: $why"
    }

    scp -i $KeyPath -o BatchMode=yes "${Server}:/tmp/drain.tgz" "$dst\"
    if ($LASTEXITCODE -ne 0) { throw "scp failed ($LASTEXITCODE)" }

    tar xzf "$dst\drain.tgz" -C $dst
    if ($LASTEXITCODE -gt 1) { throw "extract failed ($LASTEXITCODE)" }
    Remove-Item "$dst\drain.tgz"

    $files = Get-ChildItem "$dst\data" -File
    if (-not $files) { throw "nothing extracted" }
    $mb      = [math]::Round(($files | Measure-Object Length -Sum).Sum / 1MB, 1)
    $newest  = ($files | Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 1)
    $ageMin  = [math]::Round(((Get-Date).ToUniversalTime() - $newest.LastWriteTimeUtc).TotalMinutes, 1)

    # The check that would have caught the 24-hour blind spot on the first run.
    if ($MaxAgeMinutes -gt 0 -and $ageMin -gt $MaxAgeMinutes) {
        "$(Get-Date -Format s) STALE-> drain_$stamp : newest file is $ageMin min old " +
        "($($newest.Name)) — the box is not producing fresh tape, or the pull is not reaching it" |
            Add-Content $log
        Write-Warning "STALE PULL: newest file is $ageMin minutes old ($($newest.Name))."
        Write-Warning "Check the loggers:  ssh -i $KeyPath $Server ""systemctl is-active 'bot-logger5@*' 'bot-logger15@*'; df -h /; ls -l --time-style=full-iso $RemoteDir/data | tail -5"""
        exit 2
    }

    "$(Get-Date -Format s) OK   -> drain_$stamp ($($files.Count) files, $mb MB, newest ${ageMin}m old)" |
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

    Write-Host "drain_$stamp : $($files.Count) files, $mb MB, newest $ageMin min old"
    Write-Host "audit it:  python3 tools\tape_health.py $dst\data\convergence_*.jsonl"
}
catch {
    "$(Get-Date -Format s) FAIL -> drain_$stamp : $_" | Add-Content $log
    Write-Error $_
    exit 1
}
