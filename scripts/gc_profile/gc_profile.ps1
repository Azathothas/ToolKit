$ErrorActionPreference = 'Stop'

if ($PSVersionTable.PSVersion.Major -lt 7 -or -not [System.OperatingSystem]::IsWindows()) {
    [Console]::Error.WriteLine('gc_profile: this source launcher requires PowerShell 7 on Windows.')
    exit 4
}

if ($args.Count -lt 2 -or $args[0] -cne '-PythonExe' -or $args[1] -isnot [string]) {
    [Console]::Error.WriteLine('gc_profile: supply -PythonExe and an explicit absolute Python executable.')
    exit 2
}

$python = $args[1]
if ($python -notmatch '^[A-Za-z]:[\\/][^:]*\\?\.exe$' -or -not [System.IO.File]::Exists($python)) {
    [Console]::Error.WriteLine('gc_profile: supply -PythonExe and an explicit absolute Python executable.')
    exit 2
}

$startInfo = [System.Diagnostics.ProcessStartInfo]::new()
$startInfo.FileName = $python
$startInfo.UseShellExecute = $false
$startInfo.WorkingDirectory = $PSScriptRoot
$startInfo.Environment.Clear()
$startInfo.Environment['SystemRoot'] = [Environment]::GetFolderPath([Environment+SpecialFolder]::Windows)
foreach ($argument in @('-I', '-B', '-X', 'utf8', [System.IO.Path]::Combine($PSScriptRoot, 'gc_profile.py'))) {
    $startInfo.ArgumentList.Add($argument)
}
for ($index = 2; $index -lt $args.Count; $index++) {
    $startInfo.ArgumentList.Add([string]$args[$index])
}

try {
    $child = [System.Diagnostics.Process]::Start($startInfo)
    try {
        $child.WaitForExit()
        $exitCode = $child.ExitCode
    }
    finally {
        $child.Dispose()
    }
}
catch {
    [Console]::Error.WriteLine('gc_profile: could not run the explicit source interpreter.')
    exit 9
}
exit $exitCode
