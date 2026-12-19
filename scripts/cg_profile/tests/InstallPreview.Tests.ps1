# SPDX-License-Identifier: 0BSD
Describe 'Install preview and stale gateway cleanup' {
    BeforeAll {
        . (Join-Path $PSScriptRoot '../cg_profile.ps1')
    }

    It 'explains which homes and providers install updates' {
        $help = pwsh -NoProfile -File "$PSScriptRoot/../cg_profile.ps1" help | Out-String
        $help | Should Match 'install .*selected signed-in profiles.*provider only for profiles using the Dot gateway'
    }

    It 'previews selected signed-in profiles once with either switch' {
        foreach ($flag in 'DryRun', 'WhatIf') {
            $options = @{ $flag = $true; Destination = (Join-Path $TestDrive 'bin') }
            . (Join-Path $PSScriptRoot '../cg_profile.ps1') install -Profile 'one,alias1,two' @options
            $cfg = New-DefaultConfig
            $cfg.profiles.one = @{ userDataDir = (Join-Path $PSScriptRoot 'scratch-one'); aliases = @('alias1') }
            $cfg.profiles.two = @{ userDataDir = (Join-Path $PSScriptRoot 'scratch-two'); gateway = @{ port = 19001 } }
            $cfg.profiles.other = @{ userDataDir = (Join-Path $PSScriptRoot 'scratch-other') }
            function Read-Config { [pscustomobject]@{ Config = $cfg } }
            function Assert-InstallPrerequisites {}
            function Get-ChatGptInstances {}
            function Test-ProfileSignedIn { $true }
            function Invoke-ProfileGateway { throw 'Unexpected gateway action' }
            $script:Plans = @()
            function Invoke-DotBridgeJson($Arguments) {
                if ($Arguments -notcontains '--dry-run') { throw 'Expected a dry run' }
                $script:Plans += $Arguments -join '|'
                if ($Arguments[0] -eq 'install') {
                    $move = @{ count = 2; source = 'old'; destination = 'new' }
                    return [pscustomobject]@{ status = 'would install'; checkout_moves = @($move) }
                }
                [pscustomobject]@{ changed = $true; changes = @('MCP'); notices = @(); dry_run = $true; backend = 'codex' }
            }
            # Dot-sourcing ends the script's common parameter scope before invoking the function.
            $output = Invoke-Install -WhatIf:($flag -eq 'WhatIf') 6>&1 | Out-String
            $script:Plans.Count | Should Be 3
            $script:Plans[0] | Should Match 'setup-plan.*one.*false.*two.*true'
            $script:Plans[1] | Should Match 'one.*setup-profile'
            $script:Plans[2] | Should Match 'two.*setup-profile.*--port'
            $output | Should Match 'Moving 2 profiles from checkout old to checkout new'
            $output | Should Match 'Running clients keep the old path until restarted'
            $output | Should Match "Setup 'one'.*would update MCP"
            $output | Should Match "Setup 'two'.*would update MCP"
            Test-Path -LiteralPath $options.Destination | Should Be $false
        }
    }

    It 'rejects empty, unknown and shared targets before installing shims' {
        $cfg = New-DefaultConfig
        $cfg.profiles.shared = @{ userDataDir = $TestDrive; shareCodexHome = $true }
        foreach ($targetList in ',', 'default,unknown', 'shared') {
            . (Join-Path $PSScriptRoot '../cg_profile.ps1') install -Profile $targetList
            $rejected = $false
            try { $null = @(Get-InstallViews $cfg) } catch { $rejected = $true }
            if (-not $rejected) { throw "Accepted invalid selection [$targetList] ($InstallProfile)" }
        }
    }

    It 'skips automatic setup of the implicit stock home with an alternate registry' {
        . (Join-Path $PSScriptRoot '../cg_profile.ps1') -ConfigPath (Join-Path $TestDrive 'alternate.json')
        $view = Get-ProfileView (New-DefaultConfig) default
        $view.UnmanagedDefault | Should Be $true
        function Invoke-DotBridgeJson { throw 'Unexpected bridge call' }
        Invoke-ProfileSetup $view -Automatic
    }

    It 'refuses explicit stock setup until an alternate registry includes default' {
        . (Join-Path $PSScriptRoot '../cg_profile.ps1') -ConfigPath (Join-Path $TestDrive 'alternate.json')
        $cfg = New-DefaultConfig
        function Invoke-DotBridgeJson { throw 'Unexpected bridge call' }
        { Invoke-ProfileSetup (Get-ProfileView $cfg default) -Confirm:$false } | Should Throw 'must include the default profile'
        $cfg.profiles.default = @{}
        (Get-ProfileView $cfg default).UnmanagedDefault | Should Be $false
    }

    It 'keeps a running Dot provider when the registry has no gateway' {
        . (Join-Path $PSScriptRoot '../cg_profile.ps1')
        $cfg = New-DefaultConfig
        $cfg.profiles.active = @{ userDataDir = (Join-Path $TestDrive 'active') }
        $view = Get-ProfileView $cfg active
        $root = Join-Path $view.EffectiveCodexDir '.dot_bridge'
        [void][IO.Directory]::CreateDirectory($root)
        [IO.File]::WriteAllText((Join-Path $root 'managed.json'), '{}')
        function Invoke-DotBridgeJson($Arguments) {
            if ($Arguments -contains 'setup-profile') {
                return [pscustomobject]@{ changed = $false; changes = @(); backend = 'dots'; notices = @() }
            }
            if ($Arguments -contains '--owner-only') { return [pscustomobject]@{ running = $true; port = 19001 } }
            throw 'Unexpected gateway stop'
        }
        $output = Invoke-ProfileSetup $view -Automatic -Running @('running') 6>&1 | Out-String
        $output | Should Match 'active provider uses this gateway'
        $output | Should Not Match 'Stopped|updated stale gateway'
    }

    It 'warns when ownership changed without retrying an unconditional stop' {
        . (Join-Path $PSScriptRoot '../cg_profile.ps1')
        $cfg = New-DefaultConfig
        $cfg.profiles.replaced = @{ userDataDir = (Join-Path $TestDrive 'replaced') }
        $view = Get-ProfileView $cfg replaced
        $root = Join-Path $view.EffectiveCodexDir '.dot_bridge'
        [void][IO.Directory]::CreateDirectory($root)
        [IO.File]::WriteAllText((Join-Path $root 'managed.json'), '{}')
        function Invoke-DotBridgeJson($Arguments) {
            if ($Arguments -contains 'setup-profile') {
                return [pscustomobject]@{ changed = $false; changes = @(); backend = 'codex'; notices = @() }
            }
            if ($Arguments -contains 'stop' -and $Arguments -contains '--if-unused') {
                return [pscustomobject]@{ stopped = $false; warning = 'Gateway ownership changed during setup.' }
            }
            throw 'Unexpected gateway call'
        }
        $output = Invoke-ProfileSetup $view -Confirm:$false 6>&1 | Out-String
        $output | Should Match 'ownership changed'
        $output | Should Not Match 'Stopped|updated stale gateway'
    }

    It 'finds an unhealthy owner and stops it only once during setup' {
        . (Join-Path $PSScriptRoot '../cg_profile.ps1')
        $cfg = New-DefaultConfig
        $cfg.profiles.demo = @{ userDataDir = $TestDrive }
        $view = Get-ProfileView $cfg demo
        $root = Join-Path $view.EffectiveCodexDir '.dot_bridge'
        [void][IO.Directory]::CreateDirectory($root)
        [IO.File]::WriteAllText((Join-Path $root 'managed.json'), '{}')
        $script:Stops = 0
        function Invoke-DotBridgeJson($Arguments) {
            if ($Arguments -contains 'setup-profile') {
                return [pscustomobject]@{ changed = $false; changes = @(); backend = 'codex'; notices = @(); dry_run = $DryRun }
            }
            if ($Arguments -contains '--owner-only') {
                return [pscustomobject]@{ running = ($script:Stops -eq 0); port = 24862 }
            }
            if ($Arguments -contains 'stop' -and $Arguments -contains '--if-unused') {
                $script:Stops++
                [IO.File]::Delete((Join-Path $root 'managed.json'))
                return [pscustomobject]@{ stopped = $true }
            }
            throw 'Unexpected arguments'
        }
        Get-UnconfiguredGateway $view | Should Match '24862.*gateway stop'
        Set-Variable -Name DryRun -Value $true
        Invoke-ProfileSetup $view 6>$null
        $script:Stops | Should Be 0
        Set-Variable -Name DryRun -Value $false
        Invoke-ProfileSetup $view -Confirm:$false 6>$null
        Invoke-ProfileSetup $view -Confirm:$false 6>$null
        $script:Stops | Should Be 1
        Get-UnconfiguredGateway $view | Should BeNullOrEmpty
    }
}
