# SPDX-License-Identifier: 0BSD
# login, check, run and env for a profile without the app. Codex, the browser and dot_bridge are stand-ins, the home
# folder is a test folder, and every case runs the tool as its own process.
Describe 'Sign-in and programs without the app' {
    BeforeAll {
        $script:Tool = (Resolve-Path (Join-Path $PSScriptRoot '../cg_profile.ps1')).Path
        $script:Shell = (Get-Process -Id $PID).Path
        # In the checkout, as the main suite: the tool refuses a profile folder below AppData.
        $script:Root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot "../../../.tmp/cg_profile-tests/signin-$([guid]::NewGuid().ToString('N').Substring(0, 6))"))

        function Get-Mail([string]$User) { "$User@example.org" }

        function New-SignIn([string]$User, [string]$Workspace = 'ws-one', [string]$Mark = 'old') {
            $claims = @{ email = (Get-Mail $User); mark = $Mark; 'https://api.openai.com/auth' = @{
                    chatgpt_account_id = $Workspace; chatgpt_user_id = "user-$User"; chatgpt_plan_type = 'business' } } | ConvertTo-Json -Compress
            $body = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($claims)).TrimEnd('=').Replace('+', '-').Replace('/', '_')
            return @{ tokens = @{ id_token = "h.$body.s"; access_token = "h.$body.s"; account_id = $Workspace } } | ConvertTo-Json -Compress
        }

        # A fresh home with two profiles, and the stand-ins beside it.
        function New-Case([string]$Name) {
            $dir = Join-Path $script:Root $Name
            [void][IO.Directory]::CreateDirectory("$dir/user")
            $case = [pscustomobject]@{ Dir = $dir; Config = "$dir/cfg.json"; One = "$dir/profiles/one/.codex"; Two = "$dir/profiles/two/.codex"; Env = @{} }
            foreach ($d in $case.One, $case.Two) { [void][IO.Directory]::CreateDirectory($d) }
            @{ version = 1; root = "$dir/profiles"; profiles = @{
                    one = @{ email = (Get-Mail 'anna'); userDataDir = "$dir/profiles/one"; env = @{ OWN_SETTING = 'hidden value' } }
                    two = @{ email = (Get-Mail 'berta'); userDataDir = "$dir/profiles/two" }
                } } | ConvertTo-Json -Depth 6 | Set-Content $case.Config
            Set-Content "$dir/no-app.exe" 'not a program'
            Set-Content "$dir/codex.cmd" "@`"$($script:Shell)`" -NoProfile -File `"%~dp0codex.ps1`" %*"
            Set-Content "$dir/browser.cmd" '@echo %* >"%~dp0browser.log"'
            # Answers like codex app-server. It writes the sign-in of next.json into its CODEX_HOME.
            Set-Content "$dir/codex.ps1" @'
$log = Join-Path $PSScriptRoot 'codex.log'
"args $($args -join ' ')" | Add-Content $log
"leak $env:OPENAI_API_KEY$env:CODEX_THREAD_ID" | Add-Content $log
while ($null -ne ($line = [Console]::In.ReadLine())) {
    $m = $line | ConvertFrom-Json
    if ($m.id -eq 1) { '{"id":1,"result":{}}' }
    if ($m.method -eq 'account/login/start') {
        "kind $($m.params.type)" | Add-Content $log
        if ($env:TEST_REFUSE) { '{"id":2,"error":{"code":-32600,"message":"Port 1455 is in use"}}'; continue }
        '{"id":2,"result":{"type":"x","loginId":"L1","authUrl":"https://auth.example.org/start?state=1","verificationUrl":"https://auth.example.org/device","userCode":"ABCD-1234"}}'
        $old = Join-Path (Split-Path $env:CODEX_HOME) 'auth.json'
        "old $(if (Test-Path $old) { (Get-FileHash $old).Hash } else { 'none' })" | Add-Content $log
        if ($env:TEST_FAIL) { '{"method":"account/login/completed","params":{"loginId":"L1","success":false,"error":"closed by the user"}}'; continue }
        Copy-Item (Join-Path $PSScriptRoot 'next.json') (Join-Path $env:CODEX_HOME 'auth.json')
        '{"method":"account/login/completed","params":{"loginId":"other","success":false}}'
        '{"method":"account/login/completed","params":{"loginId":"L1","success":true,"error":null}}'
    }
}
'ended' | Add-Content $log
'@
            Set-Content "$dir/bridge.ps1" @'
$codexHome = $args[1]
$what = $args[2]
"$what $(Split-Path (Split-Path $codexHome) -Leaf)" | Add-Content (Join-Path $PSScriptRoot 'bridge.log')
$file = Join-Path $codexHome "$what.json"
if (Test-Path $file) { Get-Content $file -Raw } else { '{"tool":{"status":"current"}}' }
$code = Join-Path $codexHome "$what.code"
exit $(if (Test-Path $code) { [int](Get-Content $code) } else { 0 })
'@
            return $case
        }

        function Invoke-Tool($Case, [string[]]$Arguments, [string]$File = $script:Tool, [string]$Exe = $script:Shell) {
            $psi = [Diagnostics.ProcessStartInfo]::new($Exe)
            if ($Exe -eq $script:Shell) { foreach ($a in '-NoLogo', '-NoProfile', '-NonInteractive', '-File', $File) { $psi.ArgumentList.Add($a) } }
            foreach ($a in $Arguments) { $psi.ArgumentList.Add($a) }
            $psi.UseShellExecute = $false
            $psi.CreateNoWindow = $true
            $psi.RedirectStandardOutput = $true
            $psi.RedirectStandardError = $true
            $psi.RedirectStandardInput = $true
            $psi.WorkingDirectory = $Case.Dir
            $psi.Environment['USERPROFILE'] = "$($Case.Dir)/user"
            $psi.Environment['APPDATA'] = "$($Case.Dir)/user/appdata"
            $psi.Environment['CG_PROFILES_CONFIG'] = $Case.Config
            $psi.Environment['CG_PROFILE_BRIDGE'] = "$($Case.Dir)/bridge.ps1".Replace('/', '\')
            $psi.Environment['NO_COLOR'] = '1'
            $psi.Environment['OPENAI_API_KEY'] = 'of-the-caller'
            $psi.Environment['CODEX_THREAD_ID'] = 'of-the-caller'
            foreach ($k in $Case.Env.Keys) { $psi.Environment[$k] = $Case.Env[$k] }
            $p = [Diagnostics.Process]::Start($psi)
            $p.StandardInput.Close()
            $out = $p.StandardOutput.ReadToEndAsync(); $err = $p.StandardError.ReadToEndAsync()
            if (-not $p.WaitForExit(90000)) { $p.Kill($true); throw 'The tool did not end.' }
            return [pscustomobject]@{ Code = $p.ExitCode; Out = $out.Result; Err = $err.Result; All = $out.Result + $err.Result }
        }

        function Invoke-Login($Case, [string[]]$More = @("-Browser", "$($Case.Dir)/browser.cmd")) {
            return Invoke-Tool $Case (@('login', 'one', '-CodexExe', "$($Case.Dir)/codex.cmd") + $More)
        }

        # A tool without 'run' would start the desktop app for these words. This app cannot start.
        function Set-NoApp($Case) {
            $cfg = Get-Content $Case.Config -Raw | ConvertFrom-Json -AsHashtable
            $cfg.app = @{ exePath = "$($Case.Dir)/no-app.exe" }
            $cfg | ConvertTo-Json -Depth 6 | Set-Content $Case.Config
        }

        function Get-Leftover($Case) { @(Get-ChildItem $Case.One -Force -Directory -Filter '.login-home-*') }
    }

    AfterAll { if (Test-Path $script:Root) { Remove-Item $script:Root -Recurse -Force } }

    It 'signs in with a browser folder of its own and keeps the old file, and its rights, until the end' {
        $c = New-Case 'login'
        Set-Content "$($c.One)/auth.json" (New-SignIn 'anna')
        & icacls "$($c.One)/auth.json" /inheritance:r /grant:r "$([Security.Principal.WindowsIdentity]::GetCurrent().Name):(F)" | Out-Null
        $rights = (Get-Acl "$($c.One)/auth.json").Sddl
        $old = (Get-FileHash "$($c.One)/auth.json").Hash
        Set-Content "$($c.Dir)/next.json" (New-SignIn 'anna' -Mark 'new')
        $r = Invoke-Login $c
        $r.All | Should Match "'one' is signed in as a\*\*\*@example.org"
        $r.Code | Should Be 0
        $r.All | Should Not Match ([regex]::Escape((Get-Mail 'anna')))
        (Get-FileHash "$($c.One)/auth.json").Hash | Should Be (Get-FileHash "$($c.Dir)/next.json").Hash
        (Get-Acl "$($c.One)/auth.json").Sddl | Should Be $rights
        $log = Get-Content "$($c.Dir)/codex.log" -Raw
        $log | Should Match "old $old"
        $log | Should Match 'kind chatgpt\b'
        $log | Should Match 'cli_auth_credentials_store=file app-server'
        $log | Should Match '(?m)^leak \r?$'
        $log | Should Match 'ended'
        $asked = Get-Content "$($c.Dir)/browser.log" -Raw
        $asked | Should Match '\.login-browser'
        $asked | Should Match 'https://auth\.example\.org/start\?state=1'
        (Get-Leftover $c).Count | Should Be 0
    }

    It 'signs in with a device code and opens no browser' {
        $c = New-Case 'device'
        Set-Content "$($c.Dir)/next.json" (New-SignIn 'anna')
        $r = Invoke-Login $c @('--device-auth')
        $r.Code | Should Be 0
        $r.All | Should Match 'https://auth\.example\.org/device.*ABCD-1234'
        Get-Content "$($c.Dir)/codex.log" -Raw | Should Match 'kind chatgptDeviceCode'
        Test-Path "$($c.Dir)/browser.log" | Should Be $false
        Test-Path "$($c.One)/auth.json" | Should Be $true
    }

    It 'refuses <Case> and leaves the old sign-in' -TestCases @(
        @{ Case = 'the address of another member'; User = 'clara'; Workspace = 'ws-one'; Email = $true; More = @('-Force'); Words = 'signed in as c\*\*\*@example.org, but ''one'' is for a\*\*\*@' }
        @{ Case = 'the user of another profile'; User = 'berta'; Workspace = 'ws-one'; Email = $true; More = @('-Force'); Words = 'the user that profile ''two'' already has' }
        @{ Case = 'another workspace of the same member'; User = 'anna'; Workspace = 'ws-two'; Email = $true; More = @(); Words = 'another user or workspace than before' }
        @{ Case = 'another member when no address is set'; User = 'clara'; Workspace = 'ws-one'; Email = $false; More = @(); Words = 'another user or workspace than before' }
    ) {
        param($Case, $User, $Workspace, $Email, $More, $Words)
        $c = New-Case ('wrong-' + $Case.Replace(' ', '-'))
        if (-not $Email) {
            $cfg = Get-Content $c.Config -Raw | ConvertFrom-Json -AsHashtable
            $cfg.profiles.one.Remove('email')
            $cfg | ConvertTo-Json -Depth 6 | Set-Content $c.Config
        }
        Set-Content "$($c.One)/auth.json" (New-SignIn 'anna')
        Set-Content "$($c.Two)/auth.json" (New-SignIn 'berta')
        $old = (Get-FileHash "$($c.One)/auth.json").Hash
        Set-Content "$($c.Dir)/next.json" (New-SignIn $User $Workspace 'new')
        $r = Invoke-Login $c (@('-Browser', "$($c.Dir)/browser.cmd") + $More)
        $r.Code | Should Be 1
        $r.All | Should Match $Words
        $r.All | Should Match 'The old sign-in of this profile is unchanged'
        (Get-FileHash "$($c.One)/auth.json").Hash | Should Be $old
        (Get-Leftover $c).Count | Should Be 0
    }

    It 'keeps the old sign-in when <Case>' -TestCases @(
        @{ Case = 'the person closes the window'; Set = 'TEST_FAIL'; Words = 'The sign-in failed: closed by the user' }
        @{ Case = 'the program refuses to start'; Set = 'TEST_REFUSE'; Words = 'Codex CLI refused to start the sign-in: Port 1455 is in use' }
    ) {
        param($Case, $Set, $Words)
        $c = New-Case ('stop-' + $Case.Replace(' ', '-'))
        $c.Env[$Set] = '1'
        Set-Content "$($c.One)/auth.json" (New-SignIn 'anna')
        $old = (Get-FileHash "$($c.One)/auth.json").Hash
        $r = Invoke-Login $c
        $r.Code | Should Be 1
        $r.All | Should Match $Words
        (Get-FileHash "$($c.One)/auth.json").Hash | Should Be $old
        (Get-Leftover $c).Count | Should Be 0
    }

    It 'accepts another workspace with -Force and says what is not known about two seats' {
        $c = New-Case 'seats'
        Set-Content "$($c.One)/auth.json" (New-SignIn 'anna' 'ws-two')
        Set-Content "$($c.Two)/auth.json" (New-SignIn 'berta')
        Set-Content "$($c.Dir)/next.json" (New-SignIn 'anna')
        $r = Invoke-Login $c @('-Browser', "$($c.Dir)/browser.cmd", '-Force')
        $r.Code | Should Be 0
        $r.All | Should Match "The same workspace: 'two'"
        $r.All | Should Match 'The cause is not known'
    }

    It 'previews a sign-in and starts nothing' {
        $c = New-Case 'preview'
        (Invoke-Login $c @('-Browser', "$($c.Dir)/browser.cmd", '-WhatIf')).Code | Should Be 0
        Test-Path "$($c.Dir)/codex.log" | Should Be $false
    }

    It 'checks each sign-in and separates the states by exit code' {
        $c = New-Case 'check'
        $ok = '{"preflight":{"source":"wham_usage","limit_reached":false,"allowed":true}}'
        $states = @(
            @{ Json = $ok; Code = 0; Exit = 0; State = 'ok' }
            @{ Json = '{"error":"The sign-in of one was revoked. Sign in again: cg_profile login one","code":"reauth_required"}'; Code = 1; Exit = 3; State = 'sign_in_again' }
            @{ Json = '{"preflight":{"source":"wham_usage","limit_reached":true,"allowed":false,"five_hour_window":{"used_percent":100,"reset_at":"2026-12-26T01:00:00Z"},"weekly_window":null}}'; Code = 0; Exit = 4; State = 'limit_reached' }
            @{ Json = '{"preflight":{"source":"none"},"wham_usage_error":"backend_error","fault_code":"upstream_unreachable"}'; Code = 0; Exit = 5; State = 'no_network' }
            @{ Json = '{"preflight":{"source":"none"},"wham_usage_error":"forbidden"}'; Code = 0; Exit = 1; State = 'unknown' }
            @{ Json = '{"preflight":{"source":"none"},"wham_usage_error":"refresh_failed"}'; Network = 'false'; Code = 0; Exit = 5; State = 'no_network' }
            # The same code for a key that is good: a proxy refused it. No new sign-in helps.
            @{ Json = '{"preflight":{"source":"none"},"wham_usage_error":"refresh_failed"}'; Network = 'true'; Expired = 'false'; Code = 0; Exit = 1; State = 'unknown' }
            @{ Json = '{"preflight":{"source":"none"},"wham_usage_error":"refresh_failed"}'; Network = 'true'; Code = 0; Exit = 3; State = 'sign_in_again' }
            @{ Json = '{"preflight":{"source":"none"},"wham_usage_error":"refresh_failed"}'; Network = 'null'; Code = 0; Exit = 1; State = 'unknown' }
        )
        Set-Content "$($c.One)/auth.json" (New-SignIn 'anna')
        foreach ($s in $states) {
            Set-Content "$($c.One)/quota.json" $s.Json
            Set-Content "$($c.One)/quota.code" $s.Code
            Set-Content "$($c.One)/doctor.json" "{`"network`":{`"upstream_reachable`":$($s.Network ?? 'null')},`"auth`":{`"claims`":{`"expired`":$($s.Expired ?? 'true')}}}"
            $r = Invoke-Tool $c @('check', '--json')
            $r.Code | Should Be $s.Exit
            $report = $r.Out | ConvertFrom-Json
            $report.exit_code | Should Be $s.Exit
            ($report.profiles | Where-Object profile -eq 'one').state | Should Be $s.State
            # The other profile never signed in. That is no alarm until somebody asks for it by name.
            ($report.profiles | Where-Object profile -eq 'two').state | Should Be 'never_signed_in'
        }
        (Invoke-Tool $c @('check', 'two')).Code | Should Be 3
        # The most urgent state of several profiles decides.
        Set-Content "$($c.Two)/auth.json" (New-SignIn 'berta')
        Set-Content "$($c.Two)/quota.json" '{"error":"The sign-in of two was revoked. Sign in again: cg_profile login two","code":"reauth_required"}'
        Set-Content "$($c.Two)/quota.code" 1
        $r = Invoke-Tool $c @('check')
        $r.Code | Should Be 3
        $r.All | Should Match 'The sign-in of two was revoked. Sign in again: cg_profile login two'
    }

    It 'asks for no other profile after one without an answer' {
        $c = New-Case 'silent'
        foreach ($p in $c.One, $c.Two) {
            Set-Content "$p/auth.json" (New-SignIn 'anna')
            Set-Content "$p/quota.json" '{"preflight":{"source":"none"},"wham_usage_error":"backend_error","fault_code":"upstream_unreachable"}'
        }
        $r = Invoke-Tool $c @('check', '--json')
        $r.Code | Should Be 5
        @(($r.Out | ConvertFrom-Json).profiles | Where-Object state -eq 'no_network').Count | Should Be 2
        @(Get-Content "$($c.Dir)/bridge.log").Count | Should Be 1
    }

    It 'starts nothing for an empty command after --' {
        $c = New-Case 'empty'
        # The launch is a stand-in, so that no version of the tool can start an app here.
        Set-Content "$($c.Dir)/unit.ps1" @'
param([string]$Tool, [string]$Config, [string]$Words, [switch]$Session, [switch]$Bare)
if ($Words) { $env:CG_PROFILE_RUN = $Words }
if ($Session) { . $Tool run one -ConfigPath $Config -- $null } else { . $Tool run one -ConfigPath $Config }
function Invoke-Launch { 'LAUNCHED' }
function Invoke-Run { 'RAN' }
try { Invoke-Main } catch { "refused: $($_.Exception.Message)" }
'@
        $unit = { param([string[]]$More) (Invoke-Tool $c (@('-Tool', $script:Tool, '-Config', $c.Config) + $More) -File "$($c.Dir)/unit.ps1").Out.Trim() }
        & $unit @('-Words', '[]') | Should Match 'refused: Name a command after --'
        & $unit @('-Words', '[""]') | Should Match 'refused: Name a command after --'
        & $unit @('-Session') | Should Match 'refused: Name a command after --'
        & $unit @('-Words', '["x"]') | Should Be 'RAN'
        & $unit @('-Bare') | Should Be 'LAUNCHED'
    }

    It 'keeps its own lines out of the output of the program' {
        $c = New-Case 'stdout'
        Set-NoApp $c
        $cfg = Get-Content $c.Config -Raw | ConvertFrom-Json -AsHashtable
        $cfg.profiles.two.email = 'broken'
        $cfg | ConvertTo-Json -Depth 6 | Set-Content $c.Config
        $c.Env['CG_PROFILE_RUN'] = ConvertTo-Json -InputObject @($script:Shell, '-NoProfile', '-Command', '"{}"') -Compress
        $r = Invoke-Tool $c @('run', 'one')
        $r.Out.Trim() | Should Be '{}'
        $r.Err | Should Match 'problems in other profiles'
    }

    It 'empties the browser folder after a refused member' {
        $c = New-Case 'refused'
        $data = "$($c.One)/.login-browser"
        Set-Content "$($c.Dir)/next.json" (New-SignIn 'clara')
        (Invoke-Login $c).Code | Should Be 1
        Set-Content "$data/Cookies" 'clara'
        # The window is still open.
        $held = [IO.File]::Open("$data/Cookies", 'Open', 'Read', 'None')
        try { $r = Invoke-Login $c } finally { $held.Dispose() }
        $r.Code | Should Be 1
        $r.All | Should Match 'browser window of the refused sign-in is still open'
        Set-Content "$($c.Dir)/next.json" (New-SignIn 'anna')
        (Invoke-Login $c).Code | Should Be 0
        Test-Path "$data/Cookies" | Should Be $false
        # A sign-in that was right keeps its folder for the next time.
        Set-Content "$data/Cookies" 'anna'
        (Invoke-Login $c).Code | Should Be 0
        Test-Path "$data/Cookies" | Should Be $true
    }

    It 'says that the old sign-in stays when its file cannot be replaced' {
        $c = New-Case 'held'
        Set-Content "$($c.One)/auth.json" (New-SignIn 'anna')
        Set-Content "$($c.Dir)/next.json" (New-SignIn 'anna' -Mark 'new')
        $old = (Get-FileHash "$($c.One)/auth.json").Hash
        $held = [IO.File]::Open("$($c.One)/auth.json", 'Open', 'Read', 'Read')
        try { $r = Invoke-Login $c } finally { $held.Dispose() }
        $r.Code | Should Be 1
        $r.All | Should Match 'the old sign-in of this profile is unchanged'
        (Get-FileHash "$($c.One)/auth.json").Hash | Should Be $old
        (Get-Leftover $c).Count | Should Be 0
    }

    It 'removes what a crashed sign-in left, and not the folder of one that runs' {
        $c = New-Case 'crash'
        Set-Content "$($c.Dir)/next.json" (New-SignIn 'anna')
        $gone = Start-Process $script:Shell '-NoProfile', '-Command', 'exit' -WindowStyle Hidden -PassThru -Wait
        [void][IO.Directory]::CreateDirectory("$($c.One)/.login-home-$($gone.Id)-aaaa")
        [void][IO.Directory]::CreateDirectory("$($c.One)/.login-home-$PID-bbbb")
        (Invoke-Login $c).Code | Should Be 0
        @(Get-Leftover $c).Name | Should Be ".login-home-$PID-bbbb"
    }

    It 'goes on with a profile that already has the name of a later command' {
        $c = New-Case 'names'
        $cfg = Get-Content $c.Config -Raw | ConvertFrom-Json -AsHashtable
        $cfg.profiles.login = @{ userDataDir = "$($c.Dir)/profiles/login"; aliases = @('env') }
        $cfg | ConvertTo-Json -Depth 6 | Set-Content $c.Config
        $r = Invoke-Tool $c @('validate')
        $r.Code | Should Be 0
        $r.All | Should Match "'login' is a command name. Start the profile with 'launch login'"
        $r = Invoke-Tool $c @('env', 'login', '-Json')
        $r.Code | Should Be 0
        (Invoke-Tool $c @('add', 'env')).All | Should Match 'reserved'
    }

    It 'runs a program with the variables of the profile and gives its exit code back' {
        $c = New-Case 'run'
        Set-NoApp $c
        Set-Content "$($c.Dir)/show.ps1" '"$env:CODEX_HOME|$env:OPENAI_API_KEY|$env:CODEX_THREAD_ID|$env:OWN_SETTING|$($args.Count)|$($args -join ",")"; exit 7'
        $words = @($script:Shell, '-NoProfile', '-File', "$($c.Dir)/show.ps1", '-x', '--json', '', 'a b')
        $c.Env['CG_PROFILE_RUN'] = ConvertTo-Json -InputObject $words -Compress
        $r = Invoke-Tool $c @('run', 'one')
        $r.Code | Should Be 7
        $r.Out.Trim() | Should Be "$($c.One.Replace('/', '\'))|||hidden value|4|-x,--json,,a b"
        (Invoke-Tool $c @('run', 'one', '-WhatIf')).Code | Should Be 0
        $c.Env['CG_PROFILE_RUN'] = '["no-such-program"]'
        $r = Invoke-Tool $c @('run', 'one')
        $r.Code | Should Be 2
        $r.Err | Should Match "No program 'no-such-program' on PATH"
    }

    It 'takes the command after -- in a PowerShell session and gives the caller its variables back' {
        $c = New-Case 'session'
        Set-NoApp $c
        Set-Content "$($c.Dir)/show.ps1" '"$env:CODEX_HOME|$($args -join ",")"'
        Set-Content "$($c.Dir)/outer.ps1" "& '$($script:Tool)' run one -ConfigPath '$($c.Config)' -- '$($c.Dir)/show.ps1' -n 1 --json`n`"after `$env:OPENAI_API_KEY [`$env:OWN_SETTING]`""
        $r = Invoke-Tool $c @() -File "$($c.Dir)/outer.ps1"
        $r.Out | Should Match ([regex]::Escape("$($c.One.Replace('/', '\'))|-n,1,--json"))
        $r.Out | Should Match 'after of-the-caller \[\]'
    }

    It 'passes -- through the entry point for cmd.exe' {
        $c = New-Case 'shim'
        Set-NoApp $c
        . $script:Tool
        $text = Get-ShimText $script:Shell
        [IO.File]::WriteAllText("$($c.Dir)/cg_profile.cmd", $text)
        Copy-Item $script:Tool "$($c.Dir)/cg_profile.ps1"
        Set-Content "$($c.Dir)/show.ps1" '"$env:CODEX_HOME|$($args.Count)|$($args -join ",")"; exit 5'
        $r = Invoke-Tool $c @('run', 'one', '--', $script:Shell, '-NoProfile', '-File', "$($c.Dir)/show.ps1", '-c', 'x=1', 'a b') -Exe "$($c.Dir)/cg_profile.cmd"
        $r.Out | Should Match ([regex]::Escape("$($c.One.Replace('/', '\'))|3|-c,x=1,a b"))
        $r.Code | Should Be 5
        (Invoke-Tool $c @('env', 'one', '-Json') -Exe "$($c.Dir)/cg_profile.cmd").Out | Should Match 'CODEX_HOME'
    }

    It 'prints the line for this shell and no value of the profile' {
        $c = New-Case 'env'
        $r = Invoke-Tool $c @('env', 'one')
        $r.Out.Trim() | Should Be "`$env:CODEX_HOME = '$($c.One.Replace('/', '\'))'"
        $r.Err | Should Match 'OWN_SETTING'
        $r.All | Should Not Match 'hidden value'
    }

    It 'has no failure for a missing app until a profile has used it' {
        $c = New-Case 'doctor'
        Set-Content "$($c.One)/auth.json" (New-SignIn 'anna')
        Set-Content "$($c.Two)/auth.json" (New-SignIn 'berta')
        Set-Content "$($c.Dir)/doctor.ps1" @"
. '$($script:Tool)' -ConfigPath '$($c.Config)'
Initialize-Locations
function Find-ChatGptAppCandidates { @() }
function Get-ChatGptInstances { @() }
function Get-ShortcutDirs { @() }
`$read = Read-Config
Invoke-Doctor `$read.Config `$read
"exit `$(`$script:ExitCode)"
"@
        $r = Invoke-Tool $c @() -File "$($c.Dir)/doctor.ps1"
        $r.All | Should Match 'exit 0'
        $r.All | Should Match 'login, check, run and env work without it'
        $r.All | Should Not Match '\[FAIL\]'
        $r.All | Should Match 'different members of one workspace.*The cause is not known'
        Set-Content "$($c.Dir)/profiles/two/Local State" '{}'
        $r = Invoke-Tool $c @() -File "$($c.Dir)/doctor.ps1"
        $r.All | Should Match "ChatGPT Desktop not found.*Used by 'two'"
        $r.All | Should Match 'exit 1'
    }
}
