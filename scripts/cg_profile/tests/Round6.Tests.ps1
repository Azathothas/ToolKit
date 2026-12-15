# SPDX-License-Identifier: 0BSD
Describe 'Gateway and seed safety' {
    BeforeAll {
        . (Join-Path $PSScriptRoot '../cg_profile.ps1')
    }

    It 'keeps a running profile on its current port during install' {
        $cfg = New-DefaultConfig
        $cfg.profiles.default = @{ gateway = @{ port = 19543 } }
        function Test-ProfileSignedIn { $true }
        function Get-ChatGptInstances { [pscustomobject]@{ Pid = 9 } }
        function Test-InstanceMatch { $true }
        function Assert-ConfigUsable {}
        function Invoke-DotBridgeJson($Arguments) {
            if ($Arguments -notcontains '--dry-run') { throw 'Unexpected setup mutation' }
        }
        function Invoke-ProfileGateway($View,$Action) {
            if ($Action -ne 'status') { throw 'Unexpected mutation' }
            [pscustomobject]@{ running = $true; backend = 'dots'; port = 19542 }
        }
        { Install-BridgeProfiles $cfg } | Should Throw 'Restart the profile'
    }

    It 'checks the live policy again when the backend file stays the same' {
        $cfg = New-DefaultConfig
        $cfg.profiles.default = @{ gateway = @{ port = 19543; mode = 'worker' } }
        function Get-ChatGptInstances { [pscustomobject]@{ Pid = 9 } }
        function Test-InstanceMatch { $true }
        function Invoke-DotBridgeJson { [pscustomobject]@{ changed = $false; before = 'dots'; after = 'dots' } }
        function Invoke-ProfileGateway($View,$Action) {
            if ($Action -eq 'configure') { return @{ changed = $script:PolicyChange } }
            [pscustomobject]@{ running = $true; settings_match = (-not $script:Stale); mode = 'subagent' }
        }
        function Invoke-Launch { $script:Launches++ }
        $script:Launches = 0
        $script:Tgt = 'default'
        Set-Variable -Name SignedIn -Value $true
        Set-Variable -Name Json -Value $true
        foreach ($first in @($true,$false)) {
            $script:PolicyChange = $first
            $script:Stale = -not $first
            Set-Variable -Name NoRestart -Value $first
            $script:RestArgs = @('dots')
            $result = Invoke-Backend $cfg -Confirm:$false 6>$null 3>$null | ConvertFrom-Json
            $result.changed | Should Be $true
            $result.restart_required | Should Be $true
            $script:Launches | Should Be ([int](-not $first))
        }
    }

    It 'blocks named credentials and bridge backups at all depths' {
        $src = New-Item -ItemType Directory -Path (Join-Path $TestDrive 'skills/nested') -Force
        $dest = Join-Path $TestDrive 'destination'
        foreach ($item in '.npmrc','.netrc','id_ed25519','id_rsa','config.toml.dot_bridge-backup-20261215') {
            Test-SeedItemBlocked $item | Should Be $true
            [IO.File]::WriteAllText((Join-Path $src.FullName $item), 'Bearer ' + ('a' * 15))
        }
        [IO.File]::WriteAllText((Join-Path $src.FullName 'note.md'), 'safe')
        Copy-SeedSafe $src.Parent $dest 6>$null 3>$null | Should Be $true
        @(Get-ChildItem -LiteralPath $dest -File -Recurse -Force).Count | Should Be 1
        Test-Path -LiteralPath (Join-Path $dest 'nested/note.md') | Should Be $true
    }
}
