# SPDX-License-Identifier: 0BSD
# Pin the process before comparing the CIM timestamp (microsecond resolution).
# Kill through that same Process object, never by looking up its ID again.
function Get-PinnedProcess([int]$ProcessId, $Created) {
    if (-not $Created) { return }
    $p = $null
    try {
        $p = [Diagnostics.Process]::GetProcessById($ProcessId)
        $null = $p.Handle
        $delta = ($p.StartTime.ToUniversalTime() - $Created.ToUniversalTime()).Ticks
        if (-not $p.HasExited -and [math]::Abs($delta) -lt 10) { return $p }
    }
    catch [ArgumentException] { return }
    catch [InvalidOperationException] { $null = $_ }
    catch [ComponentModel.Win32Exception] { $null = $_ }
    if ($p) { $p.Dispose() }
}

function Stop-SnapshotProcess($Row) {
    $p = Get-PinnedProcess $Row.ProcessId $Row.CreationDate
    if ($p) {
        try { $p.Kill() }
        catch [InvalidOperationException] { $null = $_ }
        finally { $p.Dispose() }
    }
}

function Get-ChildProcessRows([int]$ParentId) {
    Get-CimInstance Win32_Process -Filter "ParentProcessId = $ParentId" -Property ProcessId, CreationDate -ErrorAction SilentlyContinue
}

# Root must be the original Process.Start result or an already pinned process.
function Stop-StartedTree([Diagnostics.Process]$Root, [switch]$ChildrenOnly) {
    if ($Root.HasExited) { return }
    $born = $Root.StartTime.ToUniversalTime()
    $rows = @(Get-ChildProcessRows $Root.Id)
    foreach ($row in $rows) {
        if (-not $row.CreationDate -or $row.CreationDate.ToUniversalTime() -le $born) { continue }
        $child = Get-PinnedProcess $row.ProcessId $row.CreationDate
        if ($child) {
            try {
                if (-not $Root.HasExited) { Stop-StartedTree $child }
            }
            finally { $child.Dispose() }
        }
    }
    if (-not $ChildrenOnly -and -not $Root.HasExited) {
        try { $Root.Kill() } catch [InvalidOperationException] { $null = $_ }
    }
}
