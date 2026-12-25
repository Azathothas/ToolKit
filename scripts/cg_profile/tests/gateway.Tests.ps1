# SPDX-License-Identifier: 0BSD
# Run these cases with Invoke-Pester. All process and gateway calls are fakes.
Describe 'cg_profile gateway safeguards' {
    It 'previews both backend changes without configuring, starting or restarting' {
        . "$PSScriptRoot/../cg_profile.ps1"
        function Resolve-ProfileName { 'scratch' }
        function Get-ProfileView { @{ IsDefault = $true; Gateway = @{ port = 29876 }; EffectiveCodexDir = 'scratch' } }
        function Invoke-ProfileGateway { throw 'gateway mutation' }
        function Get-ChatGptInstances { throw 'restart path' }
        function Invoke-DotBridgeJson($Arguments) {
            if ($Arguments -notcontains '--dry-run') { throw 'provider mutation' }
            $script:Previews += 1
            [pscustomobject]@{ changed = $true; before = 'dots'; after = 'codex' }
        }
        $script:Previews = 0
        foreach ($target in 'dots', 'codex') {
            $script:Tgt = 'scratch'
            $script:RestArgs = @($target)
            Invoke-Backend (New-DefaultConfig) -WhatIf
        }
        $script:Previews | Should Be 2
    }

    It 'honors a declined confirmation for either backend' {
        $code = @'
. './cg_profile.ps1'
function Resolve-ProfileName { 'scratch' }
function Get-ProfileView { @{ IsDefault = $true; Gateway = @{ port = 29876 }; EffectiveCodexDir = 'scratch' } }
function Invoke-ProfileGateway { throw 'gateway mutation' }
function Invoke-DotBridgeJson { throw 'provider mutation' }
$ErrorActionPreference = 'Stop'
$script:Tgt = 'scratch'
foreach ($target in 'dots','codex') {
    $script:RestArgs = @($target)
    Invoke-Backend @{} -Confirm
}
'declined both'
'@
        Push-Location "$PSScriptRoot/.."
        try {
            $result = @('n','n') | pwsh -NoProfile -Command $code
            $LASTEXITCODE | Should Be 0
            ($result | Out-String) | Should Match 'declined both'
        }
        finally { Pop-Location }
    }

    It 'blocks implicit OpenAI when custom auth prevents automatic setup' {
        . "$PSScriptRoot/../cg_profile.ps1"
        function Get-ProfileView { @{ IsDefault = $true; Name = 'scratch'; Gateway = @{ port = 29876 }; EffectiveCodexDir = 'scratch' } }
        function Find-ChatGptApp { @{} }
        function New-LaunchSpec { @{ Env = @{} } }
        function Get-ChatGptInstances {}
        function Test-IsElevated { $false }
        function Invoke-ProfileSetup { throw 'This provider uses custom credentials.' }
        function Invoke-ProfileGateway { [pscustomobject]@{ backend = 'codex'; explicit_openai = $false; wired = $false } }
        function Invoke-DotBridgeJson { [pscustomobject]@{ backend = [pscustomobject]@{ backend = 'codex'; auth_mode = $null } } }
        function Start-DetachedProcess { $script:Started = $true; throw 'started app' }
        $script:Started = $false
        $failure = ''
        try { Invoke-Launch @{ launch = @{ via = 'fake' } } 'scratch' }
        catch { $failure = $_.Exception.Message }
        $failure | Should Match 'no explicit provider'
        $script:Started | Should Be $false
    }

    It 'reports the own-token default and the independent usage relay setting' {
        $help = pwsh -NoProfile -File "$PSScriptRoot/../cg_profile.ps1" help | Out-String
        $help | Should Match 'dots: -OwnToken \(default\).*passthrough off'
        $help | Should Match '-SignedIn.*independent and off by default'
        $help | Should Match 'gateway\.usagePassthrough = true.*experimental.*block Send'
    }
}
