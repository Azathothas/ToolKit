# SPDX-License-Identifier: 0BSD
Describe 'SET installation and gateway ownership' {
    BeforeAll {
        . (Join-Path $PSScriptRoot '../cg_profile.ps1')
    }

    It 'S02 refuses a billing change from an implicit default and allows review' {
        . (Join-Path $PSScriptRoot '../cg_profile.ps1') -ConfigPath (Join-Path $TestDrive 'alt.json')
        $cfg = New-DefaultConfig
        $script:Tgt = 'default'
        $script:RestArgs = @('codex')
        function Assert-ConfigUsable {}
        function Invoke-DotBridgeJson($Arguments) {
            if ($Arguments -contains 'status') { return [pscustomobject]@{ summary = 'status'; issues = @(); backend = @{} } }
            if ($Arguments -notcontains '--dry-run') { throw 'Reached billing mutation' }
            return [pscustomobject]@{ changed = $true; before = 'dots'; after = 'codex' }
        }
        { Invoke-Backend $cfg -Confirm:$false } | Should Throw 'must include default'
        $script:RestArgs = @('codex')
        Invoke-Backend $cfg -WhatIf 6>$null
        $script:RestArgs = @('status')
        Invoke-Backend $cfg 6>$null
    }

    It 'S01 preflights automatic setup before gateway mutation' {
        $cfg = New-DefaultConfig
        $cfg.profiles.demo = @{ userDataDir = $TestDrive; gateway = @{ port = 19543 } }
        function Invoke-ProfileGateway { throw 'Reached gateway before validating the launcher' }
        function Invoke-DotBridgeJson($Arguments) {
            if ($Arguments -contains '--dry-run') { throw 'Foreign launcher' }
            throw 'Reached mutation'
        }
        { Invoke-ProfileSetup (Get-ProfileView $cfg demo) -Automatic } | Should Throw 'Foreign launcher'
    }

    It 'G02 passes the observed owner to configure and never stops separately' {
        $cfg = New-DefaultConfig
        $cfg.profiles.demo = @{ userDataDir = $TestDrive; gateway = @{ port = 19543 } }
        function Invoke-DotBridgeJson($Arguments) {
            if ($Arguments -contains 'status') {
                return [pscustomobject]@{ running = $true; backend = 'dots'; port = 19542; owner_revision = $script:Revision }
            }
            if ($Arguments -contains '--dry-run') { return @{} }
            if (($Arguments -contains 'configure') -and (($Arguments -join '|') -match '--expected-owner\|observed')) {
                throw 'Changed owner refused'
            }
            throw 'Unguarded operation'
        }
        $script:Revision = 'observed'
        { Invoke-ProfileSetup (Get-ProfileView $cfg demo) -Automatic } | Should Throw 'Changed owner refused'
        $script:Revision = $null
        { Invoke-ProfileSetup (Get-ProfileView $cfg demo) -Automatic } | Should Throw 'owner revision'
    }

    It 'S01 launch cannot fall through to a stale gateway restart after failed setup' {
        $view = @{ Name = 'scratch'; Gateway = @{ port = 19671 } }
        function Invoke-ProfileGateway($View,$Action) {
            if ($Action -ne 'status') { throw 'Reached mutation' }
            [pscustomobject]@{ running=$true; port=19671; backend='dots'; settings_match=$false }
        }
        { Start-ProfileGateway $view @() -SetupFailed } | Should Throw 'Setup failed'
    }

    It 'S03 persists the matching tool entry point and alternate registry' {
        $script:ConfigFile = Join-Path $TestDrive 'test registry.json'
        $script:BridgeCommand = Join-Path $TestDrive 'dot_bridge.exe'
        $command = Join-Path $TestDrive 'cg_profile.exe'
        [IO.File]::WriteAllText($command, '')
        [IO.File]::WriteAllText($script:BridgeCommand, '')
        function Get-StableIconPath { return $PSHOME + '\pwsh.exe' }
        $view = [pscustomobject]@{ IsDefault=$true; Name='default'; Email=$null }
        Set-ProfileShortcut $view @{} @($TestDrive) -Confirm:$false 6>$null
        $lnk = Get-ShortcutPath $TestDrive 'default'
        $shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk)
        $shortcut.TargetPath | Should Be $command
        $shortcut.Arguments | Should Match 'launch "default" -FromShortcut -ConfigPath'
        Test-ShortcutOwned $lnk | Should Be $true
        $script:ConfigFile = Join-Path $TestDrive 'different.json'
        Test-ShortcutOwned $lnk | Should Be $false
    }
}
