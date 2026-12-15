# SPDX-License-Identifier: 0BSD
Describe 'Round 4 profile boundaries' {
    BeforeAll {
        . "$PSScriptRoot/../cg_profile.ps1"
    }

    It 'rejects malformed opt-ins and protected homes before preview or mutation' {
        $script:Calls = 0
        function Invoke-ProfileGateway { $script:Calls++ }
        function Invoke-DotBridgeJson { $script:Calls++ }
        $cfg = New-DefaultConfig
        $cfg.profiles.demo = @{ userDataDir = (Join-Path $PSScriptRoot 'scratch-demo') }
        $script:Tgt = 'demo'
        foreach ($flag in 1,'true',$true) {
            $g = @{ mode = 'subagent'; port = 19671; allowCodexCredits = $flag }
            $cfg.profiles.demo.gateway = $g
            if ($flag -is [bool]) { $cfg.profiles.demo.codexHomeDir = (Join-Path $HOME '.codex') }
            else { ((Get-GatewayArgument (Get-ProfileView $cfg demo) 'configure') -join ' ') | Should Not Match 'allow-codex-credits' }
            foreach ($backend in 'codex','dots') {
                foreach ($preview in $true,$false) {
                    $script:RestArgs = @($backend)
                    { Invoke-Backend $cfg -Confirm:$false -WhatIf:$preview } | Should Throw 'config has problems'
                }
            }
        }
        $script:Calls | Should Be 0
    }

    It 'warns only on explicit full history and forwards the explicit order' {
        $cfg = New-DefaultConfig
        $cfg.profiles.default = @{ gateway = @{ port = 19671 } }
        ((Test-Config $cfg).Warnings -join ' ') | Should Not Match 'fork_full'
        ((Get-GatewayArgument (Get-ProfileView $cfg default) 'start') -join ' ') | Should Not Match 'worker-strategy'
        $cfg.profiles.default.gateway.workerStrategy = @('fork','fork_full')
        ((Test-Config $cfg).Warnings -join ' ') | Should Match 'fork_full'
        ((Get-GatewayArgument (Get-ProfileView $cfg default) 'start') -join ' ') | Should Match 'worker-strategy fork --worker-strategy fork_full'
    }

    It 'hides argument and environment values in every display' {
        function Get-ChatGptInstances {}
        function Read-State { @{ profiles = @{} } }
        function Get-DetectedAccount {}
        function Write-Line($Text) { $Text }
        $cfg = New-DefaultConfig
        $cfg.profiles.demo = @{
            userDataDir = (Join-Path $PSScriptRoot 'scratch-demo')
            env = @{ SERVICE_URL = 'https://example.invalid/?token=sampleHidden'; DSN = 'Password=sampleHidden' }
            args = @('--key=sampleHidden','--token','sampleHidden')
        }
        $script:Tgt = 'demo'
        $script:RestArgs = @()
        foreach ($format in $true,$false) {
            Set-Variable -Name Json -Value $format
            $text = Invoke-Show $cfg | Out-String
            $text | Should Match 'argumentCount'
            $text | Should Not Match 'sampleHidden'
        }
        $view = Get-ProfileView $cfg demo
        $spec = @{ Exe = 'fake'; Env = $cfg.profiles.demo.env; Args = $view.Args; WorkingDirectory = 'scratch' }
        (Show-LaunchSpec $spec $view @{ Version = '1'; Source = 'stub' } $cfg | Out-String) | Should Not Match 'sampleHidden'
        $spec.Args[2] | Should Be 'sampleHidden'
    }

    It 'blocks state at the top level and in each default seed tree' {
        $blocked = @('.envrc','.env-prod','project.db.bak','.dot_bridge','agents','supervise')
        $cfg = New-DefaultConfig
        # TestDrive can be under AppData. Profile validation must pass before the seed guard runs.
        $cfg.profiles.demo = @{ userDataDir = (Join-Path $PSScriptRoot 'scratch-demo') }
        $source = Join-Path $TestDrive 'source'
        [void][IO.Directory]::CreateDirectory($source)
        foreach ($item in $blocked) {
            Set-Variable -Name Include -Value @($item)
            { Invoke-Seed $cfg demo $source -Confirm:$false } | Should Throw 'never copied'
        }
        foreach ($tree in 'rules','skills','prompts') {
            $src = Join-Path $TestDrive $tree
            $out = Join-Path $TestDrive "out-$tree"
            [void][IO.Directory]::CreateDirectory($src)
            foreach ($item in $blocked) {
                $path = Join-Path $src $item
                if ($item -in '.dot_bridge','agents','supervise') {
                    [void][IO.Directory]::CreateDirectory($path)
                    $path = Join-Path $path 'record.json'
                }
                [IO.File]::WriteAllText($path,'private')
            }
            [IO.File]::WriteAllText((Join-Path $src 'safe.txt'),'safe')
            Copy-SeedSafe (Get-Item $src) $out 6>$null | Should Be $true
            @(Get-ChildItem -Force $out).Count | Should Be 1
            (Get-ChildItem -Force $out).Name | Should Be 'safe.txt'
        }
    }

    It 'refuses a failed gateway even after signed-in setup' {
        function Get-ProfileView { @{ IsDefault = $true; Name = 'scratch'; Gateway = @{ port = 19671 }; EffectiveCodexDir = 'scratch' } }
        function Find-ChatGptApp { @{} }
        function New-LaunchSpec { @{ Env = @{} } }
        function Get-ChatGptInstances {}
        function Test-IsElevated { $false }
        function Invoke-ProfileSetup {}
        function Invoke-ProfileGateway { throw 'gateway_mismatch' }
        function Invoke-DotBridgeJson { @{ backend = @{ backend = 'dots'; auth_mode = 'signed_in' } } }
        function Start-DetachedProcess { throw 'started app' }
        { Invoke-Launch @{ launch = @{ via = 'fake' } } 'scratch' } | Should Throw 'gateway_mismatch'
    }

    It 'applies a changed port and mode after an explicit restart' {
        $cfg = New-DefaultConfig
        $cfg.profiles.default = @{ gateway = @{ port = 19671; mode = 'worker' } }
        function Find-ChatGptApp { @{ Version = '1'; Source = 'stub'; Exe = 'fake' } }
        function Get-ProfileView { [pscustomobject]@{
            Name = 'default'; Email = $null; IsDefault = $true; EffectiveCodexDir = $TestDrive
            Gateway = $cfg.profiles.default.gateway; DelegateEffort = 'high'
        } }
        function New-LaunchSpec { @{ Env = @{}; Exe = 'fake' } }
        function Get-ChatGptInstances { [pscustomobject]@{ Pid = 1 } }
        function Test-InstanceMatch { $true }
        function Test-IsElevated { $false }
        function Stop-ProfileInstances { $script:Actions += 'stop-app'; $true }
        function Invoke-ProfileGateway($View,$Action,$ExpectedOwner) {
            $script:Actions += $Action
            if ($Action -eq 'configure' -and $ExpectedOwner -eq 'observed') { $script:Old = $false }
            [pscustomobject]@{
                owner_revision = 'observed'
                backend = 'dots'; running = ($script:Old -or $Action -eq 'start'); healthy = $true
                mode = $(if ($script:Old) { 'subagent' } else { 'worker' })
                port = $(if ($script:Old) { 19672 } else { 19671 })
                wired = $true; changed = $false; settings_match = (-not $script:Old); auth_mode = $script:AuthMode
            }
        }
        function Invoke-DotBridgeJson($Arguments) {
            if ($Arguments -contains '--dry-run') { $script:Actions += 'preview'; return }
            $script:Actions += 'setup'
            [pscustomobject]@{ backend = 'dots'; changed = $false; changes = @(); notices = @() }
        }
        function Start-DetachedProcess {
            $script:Actions += 'launch'
            [pscustomobject]@{ Pid = 0; Method = 'stub'; Via = 0 }
        }
        function Update-ProfileState {}
        function Write-LaunchLog {}
        function Confirm-Isolation {}
        Set-Variable -Name Restart -Value $true
        foreach ($auth in 'signed_in','own_token') {
            $script:AuthMode = $auth
            $script:Old = $true
            $script:Actions = @()
            Invoke-Launch $cfg default -Confirm:$false 6>$null
            ($script:Actions -join ',') | Should Be 'stop-app,preview,status,configure,setup,status,start,launch'
        }
    }

    It 'checks the restarted identity and refuses a stale gateway' {
        $view = @{ Name = 'scratch'; Gateway = @{ port = 19671 } }
        function Invoke-ProfileGateway($View,$Action,$ExpectedOwner) {
            $script:Actions += $Action
            if ($Action -eq 'configure') { $ExpectedOwner | Should Be 'observed' }
            $old = $Action -eq 'status' -or $script:Stale
            [pscustomobject]@{ owner_revision = 'observed'; backend = 'dots'; running = $true; mode = $(if ($old) { 'subagent' } else { 'worker' })
               port = $(if ($old) { 19672 } else { 19671 }); healthy = $true; wired = $true; settings_match = (-not $old) }
        }
        $script:Actions = @()
        $script:Stale = $false
        (Start-ProfileGateway $view @() 6>$null).mode | Should Be 'worker'
        ($script:Actions -join ',') | Should Be 'status,configure,start'
        { Start-ProfileGateway $view @(1) } | Should Throw 'Restart'
        $script:Stale = $true
        { Start-ProfileGateway $view @() 6>$null } | Should Throw 'Gateway is not ready'
    }
}
