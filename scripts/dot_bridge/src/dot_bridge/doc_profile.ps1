# SPDX-License-Identifier: 0BSD
# Read metadata without loading the launcher or invoking its entry point.
using namespace System.Management.Automation.Language
param([string]$Path, [switch]$Bind)
$ErrorActionPreference = 'Stop'
$errors = $null
$tree = [Parser]::ParseFile($Path, [ref]$null, [ref]$errors)
if ($errors) { throw $errors[0] }
$command = Get-Command -Name $Path
$data = [ordered]@{ Parameters = [ordered]@{}; Common = @(); Dispatch = @(); Environment = @() }
foreach ($p in $tree.ParamBlock.Parameters) {
    $data.Parameters[$p.Name.VariablePath.UserPath] = $p.Extent.Text
}
foreach ($name in $command.Parameters.Keys) {
    if (-not $data.Parameters.Contains($name)) { $data.Common += $name }
}
foreach ($stmt in $tree.EndBlock.Statements) {
    if ($stmt -isnot [AssignmentStatementAst]) { continue }
    $name = $stmt.Left.Extent.Text -replace '^\$script:', ''
    if ($name -eq 'DelegateEfforts') { $data[$name] = $stmt.Right.Expression.SafeGetValue() }
    if ($name -match '^(CommandMap|CommandSpec|GatewayFlags|TopKeys|AppKeys|LaunchKeys|ProfileKeys|Gateway(Keys|Modes|Fallbacks|Strategies|Subagents|Environments|Efforts))$') {
        $expr = $stmt.Right.Expression
        if ($expr -is [ConvertExpressionAst]) { $expr = $expr.Child }
        if ($name -eq 'GatewayEfforts' -and $expr -is [BinaryExpressionAst] -and
            $expr.Operator -eq [TokenKind]::Plus -and $expr.Left.Extent.Text -eq '$script:DelegateEfforts' -and
            $data.Contains('DelegateEfforts')) {
            $data[$name] = @($data.DelegateEfforts) + $expr.Right.SafeGetValue()
        } else {
            $data[$name] = $expr.SafeGetValue()
        }
    }
}
foreach ($node in $tree.FindAll({param($n) $n -is [SwitchStatementAst] -and $n.Condition.Extent.Text -eq '$verb'}, $true)) {
    foreach ($clause in $node.Clauses) { $data.Dispatch += $clause.Item1.Value }
}
foreach ($node in $tree.FindAll({param($n) $n -is [VariableExpressionAst] -and $n.VariablePath.DriveName -eq 'env'}, $true)) {
    $data.Environment += $node.VariablePath.UserPath.Substring(4)
}
$data.Environment = @($data.Environment | Sort-Object -Unique)
$data.Forward = @($tree.FindAll({param($n) $n -is [StringConstantExpressionAst] -and $n.Value -match '^--[a-z-]+$'},$true) |
    ForEach-Object Value | Sort-Object -Unique)
if ($Bind) {
    # Instantiate only a parameter binder from the whitelisted metadata. The script body never runs.
    $params = $tree.ParamBlock
    foreach ($p in $params.Parameters) {
        if ($p.StaticType -notin [string], [string[]], [object[]], [switch]) { throw "Unexpected type for $($p.Name)" }
        foreach ($attr in $p.Attributes) {
            if ($attr -is [AttributeAst] -and $attr.TypeName.Name -notin 'Parameter','ValidateSet','Alias') {
                throw 'Unexpected parameter attribute'
            }
        }
    }
    if ($params.Find({param($n) $n -is [CommandAst] -or $n -is [InvokeMemberExpressionAst]}, $true)) {
        throw 'Nonliteral parameter declaration'
    }
    $stub = [scriptblock]::Create("[CmdletBinding(SupportsShouldProcess, PositionalBinding=`$false)]`n"+$params.Extent.Text + "`n" + '$PSBoundParameters')
    foreach ($line in ([Console]::In.ReadToEnd() | ConvertFrom-Json)) {
        $tokens = $null
        $example = [Parser]::ParseInput($line,[ref]$tokens,[ref]$errors)
        $calls = @($example.FindAll({param($n) $n -is [CommandAst]},$true))
        if ($errors -or $calls.Count -ne 1 -or $example.EndBlock.Statements.Count -ne 1) { throw "Invalid profile example $line" }
        $items = $calls[0].CommandElements
        $named = @{}
        $positional = @()
        for ($i = 1; $i -lt $items.Count; $i++) {
            $item = $items[$i]
            if ($item.Extent.Text -eq '--') {
                # The words of another program.
                $positional += @($items | Select-Object -Skip ($i + 1) | ForEach-Object { $_.Extent.Text })
                break
            }
            if ($item -is [CommandParameterAst]) {
                $key = $item.ParameterName
                if ($key -eq 'Profile') { $key = 'InstallProfile' }
                if (-not $command.Parameters.ContainsKey($key) -or $named.ContainsKey($key)) { throw "Unknown or repeated parameter $key" }
                if ($command.Parameters[$key].ParameterType -eq [switch]) { $named[$key] = $true }
                else { $i++; $named[$key] = $items[$i].SafeGetValue() }
            }
            else { $positional += $item.SafeGetValue() }
        }
        $bound = & $stub @named @positional
        $verb = $data.CommandMap[$bound.Command]
        if (-not $verb) { $verb = 'launch' }
        $syntax = $data.CommandSpec[$verb][0]
        foreach ($key in $named.Keys) {
            if ($key -in $data.Common -or $key -in 'ConfigPath','AppExe') { continue }
            $word = if ($key -eq 'InstallProfile') { 'Profile' } else { $key }
            if ($syntax -notmatch ("-" + $word + "\b")) { throw "Unused option in $line" }
        }
        if ($verb -eq 'backend' -and $bound.Rest -and $bound.Rest[0] -cnotin 'status','dots','codex') { throw "Unknown backend in $line" }
        if ($verb -notin 'backend','alias','unalias','rename','run','check' -and $bound.Rest) { throw "Extra arguments in $line" }
        if ($syntax -match '^(PROFILE|ALIAS|OLD)' -and -not $bound.Target -and -not $bound.All -and $data.CommandMap[$bound.Command]) { throw "Missing operand in $line" }
    }
    return
}
$data | ConvertTo-Json -Depth 10 -Compress
