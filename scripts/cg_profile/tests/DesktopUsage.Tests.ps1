# SPDX-License-Identifier: 0BSD
Describe 'Signed-in Desktop API routing' {
    BeforeAll {
        . (Join-Path $PSScriptRoot '../cg_profile.ps1')
    }

    function New-DesktopFixture {
        $view = [pscustomobject]@{ EffectiveCodexDir = $TestDrive; Gateway = @{ port = 18537; usagePassthrough = $true } }
        $health = [pscustomobject]@{
            backend = 'dots'
            auth_mode = 'signed_in'
            port = 18537
            healthy = $true
            wired = $true
            settings_match = $true
            usage_passthrough = $true
            passthrough_healthy = $true
        }
        $environment = @{ CODEX_API_BASE_URL = 'stale' }
        return $view, $health, $environment
    }

    It 'uses only the healthy profile port' {
        $view, $health, $environment = New-DesktopFixture
        Set-DesktopApiEnvironment $view $health $environment
        $environment['CODEX_API_BASE_URL'] | Should Be 'http://127.0.0.1:18537/backend-api'
        (Format-GatewayHealth ($health | Select-Object *, @{ n='mode'; e={'worker'} })) | Should Match 'usagePassthrough active'
    }

    It 'drops a stale base for every failed readiness check' {
        $view, $health, $environment = New-DesktopFixture
        foreach ($key in 'healthy', 'wired', 'settings_match', 'passthrough_healthy', 'usage_passthrough') {
            $health.$key = $false
            $environment['CODEX_API_BASE_URL'] = 'stale'
            Set-DesktopApiEnvironment $view $health $environment 6>$null
            $environment.Contains('CODEX_API_BASE_URL') | Should Be $false
            $health.$key = $true
        }
        $health.port++
        Set-DesktopApiEnvironment $view $health $environment 6>$null
        $environment.Contains('CODEX_API_BASE_URL') | Should Be $false
    }

    It 'keeps Codex, own-token and opted-out profiles off the relay' {
        $view, $health, $environment = New-DesktopFixture
        $health.backend = 'codex'
        Set-DesktopApiEnvironment $view $health $environment
        $environment.Count | Should Be 0
        $health.backend = 'dots'
        $health.auth_mode = 'own_token'
        Set-DesktopApiEnvironment $view $health $environment
        $environment.Count | Should Be 0
        $health.auth_mode = 'signed_in'
        $view.Gateway.usagePassthrough = $false
        Set-DesktopApiEnvironment $view $health $environment
        $environment.Count | Should Be 0
    }

    It 'preserves explicit boolean switches in the managed arguments' {
        $view = (New-DesktopFixture)[0]
        $view.Gateway.usagePassthrough = $false
        $view.Gateway.exposeMaxModels = $false
        @(Get-GatewayProblem $view.Gateway).Count | Should Be 0
        $line = (Get-GatewayArgument $view 'start') -join ' '
        $line | Should Match '--no-usage-passthrough'
        $line | Should Match '--no-max-models'
        $view.Gateway.usagePassthrough = $true
        ((Get-GatewayArgument $view 'status') -join ' ') | Should Match '--usage-passthrough'
        $view.Gateway.usagePassthrough = 'false'
        @(Get-GatewayProblem $view.Gateway).Count | Should Be 1
    }

    It 'keeps a previously disabled relay off on an explicit signed-in switch' {
        $fixture = (New-DesktopFixture)[0]
        $fixture.Gateway.usagePassthrough = $false
        $config = New-DefaultConfig
        $config.profiles.default = @{ gateway = $fixture.Gateway }
        function Get-ProfileView { [pscustomobject]@{
            Name = 'default'; IsDefault = $true; Gateway = $fixture.Gateway; EffectiveCodexDir = $TestDrive
        } }
        function Resolve-ProfileName { 'default' }
        function Invoke-ProfileGateway {}
        function Invoke-DotBridgeJson($Arguments) {
            if (($Arguments -join ' ') -notmatch 'use dots --port 18537 --signed-in') { throw 'Missing signed-in switch' }
            [pscustomobject]@{ changed = $true; before = 'dots'; after = 'signed in' }
        }
        function Update-Config($Action, $Mutate) {
            & $Mutate $config
            [pscustomobject]@{ Config = $config }
        }
        function Get-ChatGptInstances { @() }
        function Start-ProfileGateway { $null }
        $script:Tgt = 'default'
        $script:RestArgs = @('dots')
        Set-Variable -Name SignedIn -Value $true -Scope Script
        Invoke-Backend $config 6>$null
        $fixture.Gateway.usagePassthrough | Should Be $false
    }
}
