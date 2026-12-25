# SPDX-License-Identifier: 0BSD
Describe 'Profile windows and the notification area' {
    It 'gives tray guidance once when an isolated profile is configured, even after it exits' {
        . "$PSScriptRoot/../cg_profile.ps1" -ConfigPath (Join-Path $TestDrive 'profiles.json')
        Initialize-Locations
        function Find-ChatGptAppCandidates { [pscustomobject]@{ Source='msix'; Version='test'; Exe='ChatGPT.exe'; IsElectron=$true } }
        function Get-ChatGptInstances {}
        function Get-ConsoleAttachment { @{} }
        function Get-ShortcutDirs {}
        function Get-DetectedAccount {}
        function Get-UnconfiguredGateway {}
        function Invoke-DotBridgeJson { [pscustomobject]@{} }
        $cfg = New-DefaultConfig
        $read = [pscustomobject]@{ Exists=$false }
        $stock = Invoke-Doctor $cfg $read 6>&1 | Out-String
        $stock | Should Not Match 'one tray icon'
        foreach ($name in 'one','two') {
            $cfg.profiles[$name] = @{ userDataDir=(Join-Path $TestDrive $name) }
        }
        $output = Invoke-Doctor $cfg $read 6>&1 | Out-String
        [regex]::Matches($output,'one tray icon').Count | Should Be 1
        $output | Should Match 'launch NAME'
        $script:ExitCode | Should Be 0
    }

    It 'names the selected profile when a graceful stop leaves it running' {
        . "$PSScriptRoot/../cg_profile.ps1"
        $view = [pscustomobject]@{ Name='demo'; IsDefault=$false }
        $instance = [pscustomobject]@{ Pid=401; Started=$null; DescendantPids=@() }
        function Get-VerifiedProcess {}
        function Wait-SpecsExit { $false }
        { Stop-ProfileInstances $view @($instance) -Confirm:$false } | Should Throw 'stop demo -Force'
    }
}
