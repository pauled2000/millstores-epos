# Updates Millstores EPOS to the latest approved release tag, then launches it.
#
# Intended to be the till's normal way of starting EPOS (for example from a
# Start Menu / shell:startup shortcut):
#   powershell.exe -ExecutionPolicy Bypass -File scripts\update-and-launch.ps1
#
# Safe offline: if GitHub is unreachable the currently installed version is
# launched unchanged. Updates only ever move to a pushed v* release tag, never
# to an unreviewed branch tip.

param(
    # Repository root (defaults to the parent of this script's folder).
    [string]$RepoDir = (Split-Path -Parent $PSScriptRoot),
    # Launch without applying updates.
    [switch]$NoUpdate
)

$ErrorActionPreference = 'Stop'
$logFile = Join-Path $RepoDir 'update.log'

function Write-Log([string]$Message) {
    $line = "{0} {1}" -f (Get-Date -Format 's'), $Message
    Add-Content -Path $logFile -Value $line
    Write-Host $line
}

Set-Location $RepoDir

$python = Join-Path $RepoDir '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) {
    Write-Log "ERROR: $python not found. Create the venv per README Setup on Windows."
    exit 1
}

if (-not $NoUpdate) {
    try {
        git fetch --tags --quiet origin
        if ($LASTEXITCODE -ne 0) { throw "git fetch failed (offline?)" }

        $latest = git tag --list 'v*' --sort=-version:refname | Select-Object -First 1
        if (-not $latest) { throw "no v* release tags found" }

        $current = git describe --tags --exact-match 2>$null
        if ($LASTEXITCODE -ne 0) { $current = '(untagged checkout)' }

        if ($current -ne $latest) {
            if (git status --porcelain) {
                throw "worktree has local changes; not updating from $current"
            }
            Write-Log "Updating from $current to $latest"
            git checkout --quiet --detach "refs/tags/$latest"
            if ($LASTEXITCODE -ne 0) { throw "git checkout of $latest failed" }
            & $python -m pip install --quiet -e .
            if ($LASTEXITCODE -ne 0) { throw "pip install of $latest failed" }
            Write-Log "Updated to $latest"
        }
    } catch {
        Write-Log "Update skipped: $_"
    }
}

# Prefer pythonw.exe so no console window stays open behind the till UI.
$pythonw = Join-Path $RepoDir '.venv\Scripts\pythonw.exe'
$launcher = if (Test-Path $pythonw) { $pythonw } else { $python }
Write-Log "Launching EPOS with $launcher"
& $launcher -m millstores_epos.app
exit $LASTEXITCODE
