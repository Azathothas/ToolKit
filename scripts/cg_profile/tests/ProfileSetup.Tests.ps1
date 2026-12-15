# SPDX-License-Identifier: 0BSD
Describe 'Profile setup and launch defaults' {
    BeforeAll {
        . (Join-Path $PSScriptRoot '../cg_profile.ps1')
    }

    It 'keeps implicit OpenAI profiles MCP-only during setup and installation' {
        $cfg = New-DefaultConfig
        $cfg.profiles.polaris = @{ userDataDir = (Join-Path $PSScriptRoot 'scratch-polaris') }
        $script:SetupLines = @()
        function Invoke-ProfileGateway { throw 'Unexpected gateway action' }
        function Test-ProfileSignedIn($View) { $View.Name -eq 'polaris' }
        function Invoke-DotBridgeJson($Arguments) {
            $script:SetupLines += $Arguments -join '|'
            [pscustomobject]@{ changed = $false; backend = 'codex'; changes = @(); notices = @() }
        }
        (Get-ProfileView $cfg default).Gateway | Should BeNullOrEmpty
        $view = Get-ProfileView $cfg polaris
        $view.Gateway | Should BeNullOrEmpty
        Invoke-ProfileSetup $view -Confirm:$false 6>$null
        Install-BridgeProfiles $cfg 6>$null
        $script:SetupLines.Count | Should Be 2
        foreach ($line in $script:SetupLines) {
            $line | Should Match '\.codex\|setup-profile\|--tool-set\|agents\|--default-effort\|xhigh\|--json$'
        }
    }

    It 'honors the per-profile effort and picker opt-out during dry run' {
        $cfg = New-DefaultConfig
        $cfg.profiles.demo = @{ userDataDir = $TestDrive; delegateEffort = 'high'; gateway = @{ port = 18537; exposeMaxModels = $false } }
        function Invoke-DotBridgeJson($Arguments) {
            $script:SetupLine = $Arguments -join '|'
            [pscustomobject]@{ changed = $false; backend = 'dots'; changes = @(); notices = @() }
        }
        Set-Variable -Name DryRun -Value $true
        Invoke-ProfileSetup (Get-ProfileView $cfg demo) 6>$null
        $script:SetupLine | Should Match '--tool-set\|agents\|--default-effort\|high\|--port\|18537\|--no-max-models\|--dry-run\|--json$'
        $cfg.profiles.demo.delegateEffort = 'invalid'
        ((Test-Config $cfg).Errors -join ' ') | Should Match 'delegateEffort'
    }

    It 'uses own-token mode on a bare backend switch and retains a signed-in switch' {
        $cfg = New-DefaultConfig
        $cfg.profiles.demo = @{ userDataDir = (Join-Path $PSScriptRoot 'scratch-demo'); gateway = @{ port = 18537 } }
        function Invoke-DotBridgeJson($Arguments) {
            $script:UseLine = $Arguments -join '|'
            [pscustomobject]@{ changed = $false; before = 'dots'; after = 'dots' }
        }
        $script:Tgt = 'demo'
        $script:RestArgs = @('dots')
        Set-Variable -Name DryRun -Value $true
        Invoke-Backend $cfg 6>$null
        $script:UseLine | Should Match 'use\|dots\|--port\|18537\|--dry-run'
        Set-Variable -Name SignedIn -Value $true
        $script:RestArgs = @('dots')
        Invoke-Backend $cfg 6>$null
        $script:UseLine | Should Match '--signed-in'
    }

    It 'validates setup and defaults to auto' {
        $cfg = New-DefaultConfig
        $cfg.profiles.demo = @{ userDataDir = $TestDrive }
        (Get-ProfileView $cfg demo).Setup | Should Be 'auto'
        $cfg.profiles.demo.setup = 'off'
        (Get-ProfileView $cfg demo).Setup | Should Be 'off'
        ((Test-Config $cfg).Errors -join ' ') | Should Not Match 'demo.setup'
        $cfg.profiles.demo.setup = 'invalid'
        ((Test-Config $cfg).Errors -join ' ') | Should Match 'demo.setup'
    }

    It 'honors launch setup switches without skipping launch' {
        $cfg = New-DefaultConfig
        $cfg.profiles.demo = @{ userDataDir = $TestDrive; setup = 'off' }
        $script:Order = @()
        function Find-ChatGptApp { [pscustomobject]@{ Version = 'test'; Source = 'test'; Exe = 'test' } }
        function New-LaunchSpec { [pscustomobject]@{ Env = @{}; Exe = 'test' } }
        function Get-ChatGptInstances { @() }
        function Test-IsElevated { $false }
        function Invoke-ProfileSetup { $script:Order += 'setup' }
        function Start-DetachedProcess {
            $script:Order += 'launch'
            [pscustomobject]@{ Method = 'test'; Pid = 0; Via = 0 }
        }
        function Write-LaunchLog {}
        function Update-ProfileState {}
        function Confirm-Isolation {}
        Invoke-Launch $cfg demo 6>$null
        $cfg.profiles.demo.setup = 'auto'
        Set-Variable -Name NoSetup -Value $true
        Invoke-Launch $cfg demo 6>$null
        Set-Variable -Name NoSetup -Value $false
        Invoke-Launch $cfg demo 6>$null
        ($script:Order -join ',') | Should Be 'launch,launch,setup,launch'
    }

    It 'sets up before starting the gateway and launches without injecting a managed bearer' {
        $cfg = New-DefaultConfig
        $cfg.profiles.demo = @{ userDataDir = $TestDrive; gateway = @{ port = 18537 } }
        $script:Order = @()
        function Get-ProfileView {
            [pscustomobject]@{ Name = 'demo'; IsDefault = $true; Email = $null; Gateway = @{ port = 18537 } }
        }
        function Find-ChatGptApp { [pscustomobject]@{ Version = 'test'; Source = 'test'; Exe = 'test' } }
        function New-LaunchSpec { [pscustomobject]@{ Env = @{}; Exe = 'test' } }
        function Get-ChatGptInstances { @() }
        function Test-IsElevated { $false }
        function Invoke-ProfileSetup { $script:Order += 'setup' }
        function Start-ProfileGateway {
            $script:Order += 'gateway'
            [pscustomobject]@{ mode = 'worker'; port = 18537; healthy = $true; wired = $true; backend = 'dots'
                settings_match = $true; auth_mode = 'own_token'; usage_passthrough = $false; passthrough_healthy = $false }
        }
        function Start-DetachedProcess($Spec) {
            $script:Order += 'launch'
            $script:LaunchEnv = $Spec.Env
            [pscustomobject]@{ Method = 'test'; Pid = 0; Via = 0 }
        }
        function Write-LaunchLog {}
        function Update-ProfileState {}
        function Confirm-Isolation {}
        Invoke-Launch $cfg demo 6>$null
        ($script:Order -join ',') | Should Be 'setup,gateway,launch'
        $script:LaunchEnv.Contains('DOT_BRIDGE_HTTP_TOKEN') | Should Be $false
        $script:LaunchEnv.Contains('CODEX_API_BASE_URL') | Should Be $false
    }
}
