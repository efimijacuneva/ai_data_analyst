<#
.SYNOPSIS
    The environment's instance, from the laptop (docs/runbook.md, "Daily operation"): its state,
    start and stop, and the only ways in, through SSM Session Manager (no inbound rule exists).
.DESCRIPTION
    status   the instance's state and whether SSM reaches it (the default)
    start    start it and wait until SSM reaches it (the stack starts itself at boot)
    stop     stop it: the instance's hours stop being billed (its disk and the images are not)
    open     forward http://127.0.0.1:8080 to the application; keep the window open, Ctrl+C ends it
    shell    a shell on the instance (logged to CloudWatch, /ada/ssm-sessions)

    It stops by itself after 2 idle hours, and 8 hours after each boot.
.EXAMPLE
    .\scripts\aws\host.ps1 start
    .\scripts\aws\host.ps1 open
    .\scripts\aws\host.ps1 stop
#>
param(
    [Parameter(Position = 0)]
    [ValidateSet("status", "start", "stop", "open", "shell")]
    [string]$Action = "status",
    [int]$LocalPort = 8080
)

. (Join-Path $PSScriptRoot "common.ps1")

function Get-Ping([string]$Id) {
    return Invoke-Aws ssm describe-instance-information --filters "Key=InstanceIds,Values=$Id" `
        --query "InstanceInformationList[0].PingStatus" --output text
}

$instance = Get-AdaInstance
switch ($Action) {
    "status" {
        $ping = if ($instance.State -eq "running") { Get-Ping $instance.Id } else { "-" }
        Write-Host "$($instance.Id): $($instance.State); SSM: $ping"
    }
    "start" {
        if ($instance.State -ne "running") {
            Invoke-Aws ec2 start-instances --instance-ids $instance.Id --query "StartingInstances[0].CurrentState.Name" --output text | Out-Null
            Write-Host "starting $($instance.Id)..."
            Invoke-Aws ec2 wait instance-running --instance-ids $instance.Id | Out-Null
        }
        $deadline = (Get-Date).AddMinutes(10)
        while ((Get-Ping $instance.Id) -ne "Online") {
            if ((Get-Date) -gt $deadline) { Stop-Ada "SSM does not reach $($instance.Id) after 10 minutes: see docs/runbook.md" }
            Start-Sleep -Seconds 10
        }
        Write-Host "$($instance.Id) is running and reachable; the application starts with it (a few minutes)." -ForegroundColor Green
        Write-Host "next: .\scripts\aws\host.ps1 open"
    }
    "stop" {
        Invoke-Aws ec2 stop-instances --instance-ids $instance.Id --query "StoppingInstances[0].CurrentState.Name" --output text | Out-Null
        Write-Host "stopping $($instance.Id): its hours are no longer billed once it is stopped." -ForegroundColor Green
    }
    "open" {
        if ($instance.State -ne "running") { Stop-Ada "$($instance.Id) is $($instance.State): .\scripts\aws\host.ps1 start" }
        $file = Join-Path $env:TEMP ("ada-forward-" + [guid]::NewGuid().ToString("N") + ".json")
        [IO.File]::WriteAllText($file, "{`"portNumber`":[`"8080`"],`"localPortNumber`":[`"$LocalPort`"]}")
        Write-Host "http://127.0.0.1:$LocalPort  (keep this window open; Ctrl+C ends the tunnel)" -ForegroundColor Green
        & aws ssm start-session --target $instance.Id --document-name AWS-StartPortForwardingSession `
            --parameters "file://$file" --profile $AdaProfile --region $AdaRegion
        Remove-Item $file -Force -ErrorAction SilentlyContinue
    }
    "shell" {
        if ($instance.State -ne "running") { Stop-Ada "$($instance.Id) is $($instance.State): .\scripts\aws\host.ps1 start" }
        & aws ssm start-session --target $instance.Id --profile $AdaProfile --region $AdaRegion
    }
}
