<#
.SYNOPSIS
    Run the environment's deploy document on its instance (docs/runbook.md; ADR-036, ADR-037),
    from the laptop with your own `aws login` session, and wait for the outcome.
.DESCRIPTION
    initial   the first release: installs it and runs its bootstrap.sh
    deploy    a later release: a drained switch to it (deploy.sh); any failure rolls back
    rollback  back to the previous release, on the host alone
    recover   finish an interrupted switch, on the host alone
    status    what the host runs

    initial and deploy take the release published by release.ps1: by default the checked-out
    commit's, or -Release sha-<40 hex>. Its four digests are read from ECR, so the host runs
    exactly the images that were scanned and smoked.
.PARAMETER DryRun
    The host lists what it would do and changes nothing.
.EXAMPLE
    .\scripts\aws\deploy.ps1 -Mode initial -DryRun
    .\scripts\aws\deploy.ps1 -Mode initial
    .\scripts\aws\deploy.ps1 -Mode status
#>
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("initial", "deploy", "rollback", "recover", "status")]
    [string]$Mode,
    [string]$Release = "",
    [switch]$DryRun
)

. (Join-Path $PSScriptRoot "common.ps1")

$instance = Get-AdaInstance
if ($instance.State -ne "running") {
    Stop-Ada "instance $($instance.Id) is $($instance.State): .\scripts\aws\host.ps1 start"
}
$ping = Invoke-Aws ssm describe-instance-information --filters "Key=InstanceIds,Values=$($instance.Id)" `
    --query "InstanceInformationList[0].PingStatus" --output text
if ($ping -ne "Online") {
    Stop-Ada "instance $($instance.Id) is not reachable through SSM yet ($ping): wait a minute after it starts"
}

$parameters = [ordered]@{ Mode = @($Mode); DryRun = @($(if ($DryRun) { "yes" } else { "no" })) }
if ($Mode -eq "initial" -or $Mode -eq "deploy") {
    if (-not $Release) { $Release = "sha-$(Get-AdaHead)" }
    if ($Release -notmatch '^sha-[0-9a-f]{40}$') { Stop-Ada "-Release is sha-<40 hex digits>" }
    $digests = @(foreach ($image in $AdaImages) {
        $digest = Get-AdaDigest $image $Release
        if (-not $digest) { Stop-Ada "$Release is not published (ai-data-analyst-$image): .\scripts\aws\release.ps1 first" }
        $digest
    })
    $parameters["ImageTag"] = @($Release)
    $parameters["Digests"] = @($digests -join ",")
}

# JSON in a file: the digests are one comma-separated value (the shorthand syntax would split it).
$file = Join-Path $env:TEMP ("ada-deploy-" + [guid]::NewGuid().ToString("N") + ".json")
[IO.File]::WriteAllText($file, ($parameters | ConvertTo-Json -Compress))
$document = "ada-$AdaEnvironment-deploy"
$what = if ($DryRun) { "$Mode (dry run)" } else { $Mode }
Write-Host "running $document on $($instance.Id): $what $Release" -ForegroundColor Cyan
$commandId = Invoke-Aws ssm send-command --instance-ids $instance.Id --document-name $document `
    --comment "deploy.ps1 $Mode" --parameters "file://$file" --query Command.CommandId --output text
Remove-Item $file -Force

$deadline = (Get-Date).AddMinutes(45)
do {
    Start-Sleep -Seconds 10
    $status = (& aws ssm get-command-invocation --command-id $commandId --instance-id $instance.Id `
        --query Status --output text --profile $AdaProfile --region $AdaRegion 2> $null | Out-String).Trim()
    if (-not $status) { $status = "Pending" }  # not registered yet
    Write-Host "  $status"
} while (@("Pending", "InProgress", "Delayed") -contains $status -and (Get-Date) -lt $deadline)

Write-Host ""
Invoke-Aws ssm get-command-invocation --command-id $commandId --instance-id $instance.Id `
    --query "[StandardOutputContent, StandardErrorContent]" --output text
if ($status -ne "Success") { Stop-Ada "the deployment ended with: $status (command $commandId)" }
Write-Host "`n$what finished: Success" -ForegroundColor Green
if (-not $DryRun -and ($Mode -eq "initial" -or $Mode -eq "deploy")) {
    Write-Host "open it: .\scripts\aws\host.ps1 open   then http://127.0.0.1:8080"
}
