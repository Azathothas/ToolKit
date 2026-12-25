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

    It 'stops what an exited launcher started' {
        . (Join-Path $PSScriptRoot '../../common/process-tree.ps1')
        $psi = [Diagnostics.ProcessStartInfo]::new((Join-Path ([Environment]::SystemDirectory) 'cmd.exe'))
        $psi.Arguments = '/d /c start "" /b ping.exe -n 30 127.0.0.1 >NUL'
        $psi.WorkingDirectory = [Environment]::SystemDirectory
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $root = [Diagnostics.Process]::Start($psi)
        $child = $null
        try {
            $root.WaitForExit(5000) | Should Be $true
            $row = Get-CimInstance Win32_Process -Filter "ParentProcessId=$($root.Id) AND Name='PING.EXE'"
            $child = Get-PinnedProcess $row.ProcessId $row.CreationDate
            ($null -ne $child) | Should Be $true
            Stop-StartedTree $root
            $child.WaitForExit(3000) | Should Be $true
        }
        finally { if ($child -and -not $child.HasExited) { $child.Kill() } }
    }

    It 'takes a command line for a profile only when its folder is that folder' {
        . (Join-Path $PSScriptRoot '../../common/process-tree.ps1')
        $dir = 'C:\run\t-a'
        foreach ($line in @(
                'app.exe --user-data-dir=C:\run\t-a'
                'app.exe --type=gpu --user-data-dir="C:\RUN\t-a\\" --x'
                'app.exe "--user-data-dir=C:/run/x/../t-a"'
                'app.exe --user-data-dir C:\run\t-a')) {
            Test-UserDataDir $line $dir | Should Be $true
        }
        foreach ($line in @(
                'app.exe --user-data-dir=C:\run\t-a2'
                'app.exe --user-data-dir=C:\run\t-a\sub'
                'app.exe "--note=--user-data-dir=C:\run\t-a"'
                'app.exe --user-data-dir=t-a'
                'app.exe', '', $null)) {
            Test-UserDataDir $line $dir | Should Be $false
        }
        Test-UserDataDir 'app.exe --user-data-dir="C:\a b\c"' 'C:\a b\c' | Should Be $true
    }

    It 'gives nothing for a process that this user cannot open, and does not throw' {
        . (Join-Path $PSScriptRoot '../../common/process-tree.ps1')
        # The recorded time is not the real one, so an elevated user gets nothing either.
        ($null -eq (Get-PinnedProcess (Get-Process services).Id (Get-Date))) | Should Be $true
    }

    It 'stops the children of a root that ends during the kill' {
        . (Join-Path $PSScriptRoot '../../common/process-tree.ps1')
        $psi = [Diagnostics.ProcessStartInfo]::new((Join-Path ([Environment]::SystemDirectory) 'ping.exe'), '-n 30 127.0.0.1')
        $psi.UseShellExecute = $false; $psi.CreateNoWindow = $true
        $root = [Diagnostics.Process]::Start($psi)
        Start-Sleep -Milliseconds 50
        $child = [Diagnostics.Process]::Start($psi)
        try {
            Add-Type -IgnoreWarnings -TypeDefinition 'public static class ToolKitEndingProcess { public static void Kill(System.Management.Automation.PSObject p) { throw new System.ComponentModel.Win32Exception(5); } }'
            $root | Add-Member -MemberType CodeMethod -Name Kill -Force -Value ([ToolKitEndingProcess].GetMethod('Kill'))
            function Get-ChildProcessRows([int]$ParentId) {
                if ($ParentId -eq $root.Id) { [pscustomobject]@{ ProcessId = $child.Id; CreationDate = $child.StartTime } }
            }
            Stop-StartedTree $root
            $child.WaitForExit(3000) | Should Be $true
        }
        finally { foreach ($p in $root, $child) { if (-not $p.HasExited) { $p.psbase.Kill() } } }
    }

    It 'the last step of each profile suite finds and stops an app a case left behind' {
        . (Join-Path $PSScriptRoot '../../common/process-tree.ps1')
        foreach ($tool in 'cg', 'cc', 'ag') {
            $file = Join-Path $PSScriptRoot "../../${tool}_profile/tests/${tool}_profile.tests.ps1"
            $ast = [Management.Automation.Language.Parser]::ParseFile($file, [ref]$null, [ref]$null)
            foreach ($name in 'Get-ProfileProcesses', 'Stop-ProfileApp') {
                $def = $ast.Find({ $args[0] -is [Management.Automation.Language.FunctionDefinitionAst] -and $args[0].Name -eq $name }, $true)
                . ([scriptblock]::Create($def.Extent.Text))
            }
            $last = @($ast.EndBlock.Statements | Where-Object { $_.Extent.Text -match '^(if \(\$Live\) \{ Stop-ProfileApp|\$leftover = )' })
            $last.Count | Should Be 2
            $exe = @{ cg = 'ChatGPT.exe'; cc = 'Claude.exe'; ag = 'Antigravity.exe' }[$tool]
            $Live = $true
            $script:RunRoot = 'C:\run\r1'
            $apps = [Collections.Generic.List[object]]::new()
            foreach ($dir in 'C:\run\r1\live-case\t-a', 'C:\run\r12\t-a', 'C:\else\t-a') {
                $apps.Add([pscustomobject]@{ ProcessId = $apps.Count + 1; ParentProcessId = 0; Name = $exe
                        CreationDate = [datetime]::Now; CommandLine = "$exe --user-data-dir=$dir" })
            }
            function Get-CimInstance { $apps.ToArray() }
            function Stop-SnapshotProcess {}
            function Start-Sleep {}
            . ([scriptblock]::Create($last[1].Extent.Text))
            $leftover | Should Be 1
            function Stop-SnapshotProcess($Row) { [void]$apps.Remove($Row) }
            foreach ($s in $last) { . ([scriptblock]::Create($s.Extent.Text)) }
            $leftover | Should Be 0
            @($apps | ForEach-Object { $_.ProcessId }) -join ',' | Should Be '2,3'
        }
    }

    It 'the profile suites select by the exact folder' {
        foreach ($tool in 'cg', 'cc', 'ag') {
            $file = Join-Path $PSScriptRoot "../../${tool}_profile/tests/${tool}_profile.tests.ps1"
            $ast = [Management.Automation.Language.Parser]::ParseFile($file, [ref]$null, [ref]$null)
            $def = $ast.Find({ $args[0] -is [Management.Automation.Language.FunctionDefinitionAst] -and $args[0].Name -eq 'Get-ProfileProcesses' }, $true)
            . (Join-Path $PSScriptRoot '../../common/process-tree.ps1')
            . ([scriptblock]::Create($def.Extent.Text))
            $exe = @{ cg = 'ChatGPT.exe'; cc = 'Claude.exe'; ag = 'Antigravity.exe' }[$tool]
            function Get-CimInstance {
                foreach ($n in 1, 2) {
                    [pscustomobject]@{ ProcessId = $n; ParentProcessId = 0; Name = $exe; CreationDate = [datetime]::Now
                        CommandLine = "$exe --user-data-dir=C:\run\t-a$(if ($n -eq 2) { '2' })" }
                }
            }
            @(Get-ProfileProcesses 'C:\run\t-a' | ForEach-Object { $_.ProcessId }) -join ',' | Should Be '1'
        }
    }
}
