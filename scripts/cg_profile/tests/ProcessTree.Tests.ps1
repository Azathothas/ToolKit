# SPDX-License-Identifier: 0BSD
Describe 'Windows profile test cleanup' {
    It 'rejects stale timestamps and older children, even with a matching parent ID' {
        . (Join-Path $PSScriptRoot '../../common/process-tree.ps1')
        $exe = Join-Path ([Environment]::SystemDirectory) 'ping.exe'
        $victim = [Diagnostics.Process]::Start($exe, '-n 30 127.0.0.1')
        try {
            $born = $victim.StartTime
            $stale = Get-PinnedProcess $victim.Id $born.AddMilliseconds(-1)
            ($null -eq $stale) | Should Be $true
            $root = [Diagnostics.Process]::Start($exe, '-n 30 127.0.0.1')
            try {
                # Model an orphan whose former parent's ID has been reused.
                function Get-ChildProcessRows {
                    [pscustomobject]@{ ProcessId = $victim.Id; CreationDate = $born; ParentProcessId = $root.Id }
                }
                Stop-StartedTree $root
                $root.WaitForExit(3000) | Should Be $true
                Stop-StartedTree $root
                $victim.HasExited | Should Be $false
            }
            finally { if (-not $root.HasExited) { $root.Kill() } }
        }
        finally { if (-not $victim.HasExited) { $victim.Kill() } }
    }

    It 'stops the verified child of a live shell' {
        . (Join-Path $PSScriptRoot '../../common/process-tree.ps1')
        $psi = [Diagnostics.ProcessStartInfo]::new((Join-Path ([Environment]::SystemDirectory) 'cmd.exe'))
        $psi.Arguments = '/d /c ping.exe -n 30 127.0.0.1 >NUL'
        $psi.WorkingDirectory = [Environment]::SystemDirectory
        $psi.CreateNoWindow = $true
        $root = [Diagnostics.Process]::Start($psi)
        try {
            $child = $null
            $deadline = [datetime]::UtcNow.AddSeconds(5)
            do {
                $row = Get-CimInstance Win32_Process -Filter "ParentProcessId=$($root.Id) AND Name='PING.EXE'"
                if ($row -and $row.CreationDate -gt $root.StartTime) {
                    $child = Get-PinnedProcess $row.ProcessId $row.CreationDate
                }
            } until ($child -or [datetime]::UtcNow -gt $deadline)
            ($null -ne $child) | Should Be $true
            Stop-StartedTree $root
            $root.WaitForExit(3000) | Should Be $true
            $child.WaitForExit(3000) | Should Be $true
        }
        finally {
            if ($child -and -not $child.HasExited) { $child.Kill() }
            if (-not $root.HasExited) { $root.Kill() }
        }
    }
}
