<#
.SYNOPSIS
    Publish a release to ECR from the laptop (docs/runbook.md; ADR-036, ADR-037): the four images
    of the checked-out commit under the immutable tag sha-<commit>, built if new, scanned (a
    fixable CRITICAL stops it), pushed, then pulled back by digest, scanned again and smoked.
.DESCRIPTION
    Run it from a clean checkout of the commit to release: commit first, since the tag names the
    commit and an ECR tag is never replaced. Running it again for a published release builds and
    pushes nothing, and checks the same digests again. Needs Docker Desktop, the AWS CLI signed
    in (aws login --profile ada) and, for the smoke, Python 3.10 or later.

    Then: .\scripts\aws\deploy.ps1 -Mode initial -DryRun   (the first time; later -Mode deploy)
.PARAMETER SkipSmoke
    Skip the smoke of the production stack (several minutes and a few GiB of memory). The smoke
    is the release's test: skip it only for a release that has passed it before.
.EXAMPLE
    .\scripts\aws\release.ps1
#>
param([switch]$SkipSmoke)

. (Join-Path $PSScriptRoot "common.ps1")
# 0.76.1, the image validate.sh uses; its database is kept in a volume between runs.
$Trivy = "aquasec/trivy@sha256:790fd66d1697395d8693d1acaa1ea702406a20f109b6fc7bac8db623eca6c06c"
$Scan = @("run", "--rm", "-v", "/var/run/docker.sock:/var/run/docker.sock", "-v", "ada-trivy-cache:/root/.cache/",
    $Trivy, "image", "--quiet", "--scanners", "vuln", "--ignore-unfixed")
Set-Location $AdaRepo

$tag = "sha-$(Get-AdaHead)"
$registry = Get-AdaRegistry
Write-Host "release $tag -> $registry" -ForegroundColor Cyan

# The registry login lives in a Docker config of this run's own, used only by login, push and
# pull, and deleted at the end (finally runs on Stop-Ada's exit too): ECR's password for an
# `aws login` session is longer than the Windows Credential Manager behind Docker Desktop's
# credsStore accepts ("error storing credentials ... The stub received bad data"). The
# placeholder entry matters: a config with no entry at all falls back to that same store.
$ecrConfig = Join-Path ([IO.Path]::GetTempPath()) ("ada-ecr-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $ecrConfig | Out-Null
[IO.File]::WriteAllText((Join-Path $ecrConfig "config.json"), '{"auths": {"ada.invalid": {}}}')
try {
    $password = Invoke-Aws ecr get-login-password
    $password | & docker --config $ecrConfig login --username AWS --password-stdin $registry
    if ($LASTEXITCODE -ne 0) { Stop-Ada "docker login to $registry failed" }
    $password = $null

    # --- build, scan and push what ECR does not have yet (its tags are immutable) ------------
    $missing = @($AdaImages | Where-Object { -not (Get-AdaDigest $_ $tag) })
    if ($missing.Count -gt 0) {
        $dirty = (& git -C $AdaRepo status --porcelain | Out-String).Trim()
        if ($dirty) {
            Stop-Ada "uncommitted changes: commit them first (the tag $tag must name exactly what is built):`n$dirty"
        }
        $build = @{
            backend  = @("--target", "runtime", "backend")
            frontend = @("frontend")
            mlflow   = @("infrastructure/docker/mlflow")
            host     = @("-f", "infrastructure/aws/host-bundle.Dockerfile", ".")
        }
        # --pull: the newest image behind each base tag, never an older copy cached on the laptop
        # (a cached base is how fixed CRITICAL findings reached the gate).
        foreach ($image in $missing) {
            Write-Host "building ai-data-analyst-$image" -ForegroundColor Cyan
            $context = $build[$image]
            Invoke-Checked docker build --pull --tag "$registry/ai-data-analyst-${image}:$tag" @context
        }
        foreach ($image in $missing) {
            Write-Host "scanning ai-data-analyst-$image (a fixable CRITICAL stops the release, D9)" -ForegroundColor Cyan
            Invoke-Checked docker @Scan --severity CRITICAL --exit-code 1 "$registry/ai-data-analyst-${image}:$tag"
        }
        foreach ($image in $missing) {
            Write-Host "pushing ai-data-analyst-$image" -ForegroundColor Cyan
            Invoke-Checked docker --config $ecrConfig push --quiet "$registry/ai-data-analyst-${image}:$tag"
        }
    } else {
        Write-Host "all four images of $tag are in ECR already: nothing to build or push"
    }

    # --- the release is its four digests: pull exactly those, scan and smoke them ------------
    $digests = @(foreach ($image in $AdaImages) {
        $digest = Get-AdaDigest $image $tag
        if (-not $digest) { Stop-Ada "ai-data-analyst-$image has no $tag" }
        $digest
    })
    for ($i = 0; $i -lt $AdaImages.Count; $i++) {
        $ref = "$registry/ai-data-analyst-$($AdaImages[$i])@$($digests[$i])"
        Invoke-Checked docker --config $ecrConfig pull --quiet $ref | Out-Null
        Write-Host "`n$($AdaImages[$i]): fixable HIGH and CRITICAL findings (assess the HIGH ones before deploying)" -ForegroundColor Cyan
        Invoke-Checked docker @Scan --severity "CRITICAL,HIGH" --format table $ref
        Invoke-Checked docker @Scan --severity CRITICAL --exit-code 1 $ref
    }
} finally {
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $ecrConfig
}

if ($SkipSmoke) {
    Write-Host "smoke skipped (-SkipSmoke)" -ForegroundColor Yellow
} else {
    $out = Join-Path $AdaRepo (".benchmark-out\release-smoke-" + (Get-Date -Format "yyyyMMdd-HHmmss"))
    Write-Host "smoking the release (production stack, API and browser smokes, backups): $out" -ForegroundColor Cyan
    & python infrastructure/aws/smoke/run_smoke.py --out $out --skip-build --skip-heavy --skip-calibration `
        --registry $registry --tag $tag --digests ($digests -join ",")
    if ($LASTEXITCODE -ne 0) { Stop-Ada "the smoke failed: see $out\report.json and $out\stack.log" }
}

Write-Host "`nrelease $tag is published:" -ForegroundColor Green
for ($i = 0; $i -lt $AdaImages.Count; $i++) { Write-Host ("  {0,-9} {1}" -f $AdaImages[$i], $digests[$i]) }
Write-Host "next: .\scripts\aws\deploy.ps1 -Mode initial -DryRun   (the first release; later -Mode deploy)"
