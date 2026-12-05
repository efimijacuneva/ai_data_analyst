<#
.SYNOPSIS
    The owner's AWS operator commands on Windows (docs/runbook.md). Terraform and the
    scripts/aws/*.sh scripts run in a container (infrastructure/aws/ops.Dockerfile) with your own
    `aws login --profile ada` session: nothing but Docker Desktop and the AWS CLI on the laptop.
.DESCRIPTION
    check                      who your session is (sign in first: aws login --profile ada)
    login                      sign in inside the container, if `check` cannot use the laptop's
                               session (open the link it prints, paste the code back)
    init <root>                terraform init (with <root>\backend.hcl when it exists)
    plan <root>                terraform plan, saved as <root>\plan.tfplan
    apply <root>               terraform apply of that saved plan (nothing else)
    output <root>              terraform output
    destroy <root>             terraform destroy (asks for "yes")
    terraform <root> <args>    any other Terraform command; quote arguments with = or . in them
                               <root>: bootstrap, shared or acceptance
    secrets                    create the environment's secrets (scripts/aws/init-secrets.sh)
    llm [<set-llm.sh args>]    store the language model and its key (scripts/aws/set-llm.sh;
                               Groq, openai/gpt-oss-120b by default; `llm --off`: the demo model)
    leftovers                  what is left in the account (scripts/aws/leftovers.sh)
    empty-backups [--delete]   empty the backup bucket at teardown (scripts/aws/empty-backup-bucket.sh)
    shell                      a shell in the container

    Settings (environment variables): ADA_AWS_PROFILE (ada), ADA_REGION (eu-north-1),
    ADA_ENVIRONMENT (acceptance).
.EXAMPLE
    .\scripts\aws\ops.ps1 check
    .\scripts\aws\ops.ps1 plan shared
    .\scripts\aws\ops.ps1 apply shared
    .\scripts\aws\ops.ps1 llm
#>

. (Join-Path $PSScriptRoot "common.ps1")

$command = if ($args.Count -gt 0) { [string]$args[0] } else { "help" }
$rest = @(if ($args.Count -gt 1) { $args[1..($args.Count - 1)] | ForEach-Object { [string]$_ } })

function Get-Root([string]$Name) {
    switch ($Name) {
        "bootstrap" { return "bootstrap" }
        "shared" { return "shared" }
        "acceptance" { return "environments/acceptance" }
        default { Stop-Ada "the Terraform root is bootstrap, shared or acceptance (got '$Name')" }
    }
}

function Invoke-Ops {
    $awsDir = Join-Path $env:USERPROFILE ".aws"
    if (-not (Test-Path (Join-Path $awsDir "config"))) { Stop-Ada "no AWS CLI configuration: aws login --profile $AdaProfile" }
    Write-Host "> ada-ops $($args -join ' ')" -ForegroundColor DarkGray
    & docker image inspect ada-ops:local 2> $null | Out-Null
    if ($LASTEXITCODE -ne 0) { Write-Host "preparing the operator container (the first time only: a minute or two)" }
    & docker build --quiet -t ada-ops:local -f (Join-Path $AdaRepo "infrastructure\aws\ops.Dockerfile") `
        (Join-Path $AdaRepo "scripts\aws") | Out-Null
    if ($LASTEXITCODE -ne 0) { Stop-Ada "the operator image did not build (is Docker Desktop running?)" }
    $terminal = if ([Console]::IsInputRedirected) { "-i" } else { "-it" }
    & docker run --rm $terminal -v "${AdaRepo}:/repo" -v "${awsDir}:/root/.aws" -v "ada-terraform-data:/terraform-data" `
        -e "ADA_AWS_PROFILE=$AdaProfile" -e "AWS_REGION=$AdaRegion" -w /repo ada-ops:local @args
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

switch ($command) {
    "check" { Invoke-Ops check }
    "login" { Invoke-Ops login }
    "init" {
        $root = Get-Root $rest[0]
        if (Test-Path (Join-Path $AdaRepo "infrastructure\terraform\$root\backend.hcl")) {
            Invoke-Ops terraform $root init "-input=false" "-backend-config=backend.hcl"
        } else {
            Invoke-Ops terraform $root init "-input=false"
        }
    }
    "plan" { Invoke-Ops terraform (Get-Root $rest[0]) plan "-input=false" "-out=plan.tfplan" }
    "apply" { Invoke-Ops terraform (Get-Root $rest[0]) apply "-input=false" plan.tfplan }
    "output" { Invoke-Ops terraform (Get-Root $rest[0]) output }
    "destroy" { Invoke-Ops terraform (Get-Root $rest[0]) destroy }
    "terraform" {
        $root = Get-Root $rest[0]
        $tfArgs = @(if ($rest.Count -gt 1) { $rest[1..($rest.Count - 1)] })
        Invoke-Ops terraform $root @tfArgs
    }
    "secrets" { Invoke-Ops sh scripts/aws/init-secrets.sh --environment $AdaEnvironment --region $AdaRegion }
    "llm" { Invoke-Ops sh scripts/aws/set-llm.sh --environment $AdaEnvironment --region $AdaRegion @rest }
    "leftovers" { Invoke-Ops sh scripts/aws/leftovers.sh --region $AdaRegion }
    "empty-backups" {
        $account = (Get-AdaRegistry).Split(".")[0]
        Invoke-Ops sh scripts/aws/empty-backup-bucket.sh --bucket "ada-$AdaEnvironment-backups-$account" --region $AdaRegion @rest
    }
    "shell" { Invoke-Ops bash }
    default { Get-Help $PSCommandPath -Detailed }
}
