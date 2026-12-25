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
        catch [ComponentModel.Win32Exception] { $null = $_ }
        finally { $p.Dispose() }
    }
}

function Get-ChildProcessRows([int]$ParentId) {
    Get-CimInstance Win32_Process -Filter "ParentProcessId = $ParentId" -Property ProcessId, CreationDate -ErrorAction SilentlyContinue
}

# Root must be the original Process.Start result or an already pinned process. Its open handle
# keeps Windows from reusing the PID, so a younger process with that parent PID is its child
# also after the root has exited. The root goes first: it cannot start another child then.
function Stop-StartedTree([Diagnostics.Process]$Root, [switch]$ChildrenOnly) {
    try { $null = $Root.Handle; $born = $Root.StartTime.ToUniversalTime() }
    catch [InvalidOperationException] { return }   # exited, and nothing pinned its PID
    if (-not $ChildrenOnly -and -not $Root.HasExited) {
        # Windows PowerShell raises Win32Exception for a process that is just ending.
        try { $Root.Kill(); $null = $Root.WaitForExit(1000) }
        catch [InvalidOperationException] { $null = $_ }
        catch [ComponentModel.Win32Exception] { $null = $_ }
    }
    foreach ($row in @(Get-ChildProcessRows $Root.Id)) {
        if (-not $row.CreationDate -or $row.CreationDate.ToUniversalTime() -le $born) { continue }
        $child = Get-PinnedProcess $row.ProcessId $row.CreationDate
        if ($child) {
            try { Stop-StartedTree $child }
            finally { $child.Dispose() }
        }
    }
}

# True when the command line's --user-data-dir is this folder: the parsed argument, as a
# normalised absolute path. A folder whose name only starts the same is another profile.
# -Below: the argument is a folder below this one instead.
function Test-UserDataDir([string]$CommandLine, [string]$Dir, [switch]$Below) {
    if (-not $CommandLine) { return $false }
    if (-not ('ToolKitCommandLine' -as [type])) {
        Add-Type -IgnoreWarnings -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class ToolKitCommandLine {
    [DllImport("shell32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CommandLineToArgvW(string line, out int count);
    [DllImport("kernel32.dll")] static extern IntPtr LocalFree(IntPtr p);
    public static string[] Split(string line) {
        int n; IntPtr p = CommandLineToArgvW(line, out n);
        if (p == IntPtr.Zero) return new string[0];
        try {
            var a = new string[n];
            for (int i = 0; i < n; i++) a[i] = Marshal.PtrToStringUni(Marshal.ReadIntPtr(p, i * IntPtr.Size));
            return a;
        } finally { LocalFree(p); }
    }
}
'@
    }
    $argv = [ToolKitCommandLine]::Split($CommandLine)
    $value = $null
    for ($i = 1; $i -lt $argv.Count -and $null -eq $value; $i++) {
        if ($argv[$i] -match '^(?:--|-|/)user-data-dir=(.*)$') { $value = $Matches[1] }
        elseif ($argv[$i] -match '^(?:--|-|/)user-data-dir$' -and $i + 1 -lt $argv.Count) { $value = $argv[$i + 1] }
    }
    if ($value -notmatch '^(?:[A-Za-z]:[\\/]|\\\\)') { return $false }
    try { $full = [IO.Path]::GetFullPath($value).TrimEnd('\', '/') } catch { return $false }
    $want = [IO.Path]::GetFullPath($Dir).TrimEnd('\', '/')
    if ($Below) { return $full.StartsWith($want + '\', [StringComparison]::OrdinalIgnoreCase) }
    return $full -eq $want
}
