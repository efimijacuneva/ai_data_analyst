<#
.SYNOPSIS
    Windows equivalent of the Makefile (same target names). Everything runs in Docker.
.EXAMPLE
    .\scripts\dev.ps1 up
    .\scripts\dev.ps1 test
    .\scripts\dev.ps1 revision "add users table"
#>
param(
    [Parameter(Position = 0)]
    [ValidateSet("help", "up", "down", "restart", "logs", "ps", "migrate", "revision",
                 "test", "test-unit", "lint", "format", "typecheck", "frontend-check", "eval", "check",
                 "shell")]
    [string]$Task = "help",

    [Parameter(Position = 1)]
    [string]$Message
)

$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)

function Invoke-Step([string[]]$CommandArgs) {
    Write-Host "> docker $($CommandArgs -join ' ')" -ForegroundColor DarkGray
    & docker @CommandArgs
    if ($LASTEXITCODE -ne 0) { throw "Command failed with exit code $LASTEXITCODE" }
}

$runApi = @("compose", "run", "--rm", "api")
$runApiNoDeps = @("compose", "run", "--rm", "--no-deps", "api")

switch ($Task) {
    "help"      { Get-Help $PSCommandPath -Detailed }
    "up"        { Invoke-Step @("compose", "up", "-d", "--build") }
    "down"      { Invoke-Step @("compose", "down") }
    "restart"   { Invoke-Step @("compose", "down"); Invoke-Step @("compose", "up", "-d", "--build") }
    "logs"      { Invoke-Step @("compose", "logs", "-f", "api") }
    "ps"        { Invoke-Step @("compose", "ps") }
    "migrate"   { Invoke-Step @("compose", "run", "--rm", "migrate") }
    "revision"  {
        if (-not $Message) { throw 'Usage: .\scripts\dev.ps1 revision "message"' }
        Invoke-Step ($runApi + @("alembic", "revision", "--autogenerate", "-m", $Message))
    }
    "test"      { Invoke-Step ($runApi + @("pytest", "--cov")) }
    "test-unit" { Invoke-Step ($runApiNoDeps + @("pytest", "-m", "not integration")) }
    "lint"      { Invoke-Step ($runApiNoDeps + @("sh", "-c", "ruff check . && ruff format --check .")) }
    "format"    { Invoke-Step ($runApiNoDeps + @("sh", "-c", "ruff format . && ruff check --fix .")) }
    "typecheck" { Invoke-Step ($runApiNoDeps + @("mypy")) }
    "frontend-check" { Invoke-Step @("build", "--target", "check", "frontend") }
    "eval"      { Invoke-Step ($runApiNoDeps + @("python", "-m", "evals")) }
    "check"     {
        Invoke-Step ($runApiNoDeps + @("sh", "-c", "ruff check . && ruff format --check ."))
        Invoke-Step ($runApiNoDeps + @("mypy"))
        Invoke-Step ($runApi + @("pytest", "--cov"))
        Invoke-Step @("build", "--target", "check", "frontend")
        Invoke-Step ($runApiNoDeps + @("python", "-m", "evals"))
    }
    "shell"     { Invoke-Step ($runApiNoDeps + @("bash")) }
}
