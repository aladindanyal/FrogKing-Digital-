<#
.SYNOPSIS
    Fast zero-downtime-style code deploy for FrogKing AI Shop Bot to Contabo VPS.
    Uploads git-tracked code ONLY (never overwrites production .env, PostgreSQL DB, data/, or backups/).

.EXAMPLE
    .\deploy.ps1
#>
param(
    [string]$ServerHost = "217.76.59.152",
    [string]$ServerUser = "root",
    [string]$RemoteDir = "/opt/frogking-ai-shop-bot",
    [string]$SshKey = "$env:USERPROFILE\.ssh\frogking_vps_ed25519",
    [string]$HealthUrl = "https://frogking.shop/health"
)

$ErrorActionPreference = "Stop"

if (!(Test-Path $SshKey)) {
    Write-Error "SSH deploy key not found at: $SshKey"
    exit 1
}

# Check for uncommitted tracked changes
$dirty = git status --porcelain --untracked-files=no
if ($dirty) {
    Write-Host "WARNING: You have uncommitted changes in tracked files:" -ForegroundColor Yellow
    Write-Host $dirty -ForegroundColor Yellow
    Write-Host "Commit your changes first (git archive deploys HEAD)." -ForegroundColor Yellow
    exit 1
}

$commit = (git rev-parse --short HEAD).Trim()
$tmpArchive = Join-Path $env:TEMP "frogking_deploy_$commit.tar.gz"

try {
    Write-Host "`n[1/4] Packaging git HEAD ($commit)..." -ForegroundColor Cyan
    git archive --format=tar.gz -o $tmpArchive HEAD

    Write-Host "[2/4] Uploading code archive to ${ServerUser}@${ServerHost}:${RemoteDir}..." -ForegroundColor Cyan
    scp -i $SshKey -o BatchMode=yes $tmpArchive "${ServerUser}@${ServerHost}:/tmp/frogking_deploy.tar.gz"

    Write-Host "[3/4] Extracting code & rebuilding bot container (DB, .env & data/ untouched)..." -ForegroundColor Cyan
    $remoteCmd = @'
set -e
cd __REMOTE_DIR__
tar -xzf /tmp/frogking_deploy.tar.gz
rm -f /tmp/frogking_deploy.tar.gz
chmod +x docker-entrypoint.sh scripts/backup_db.sh 2>/dev/null || true
docker compose build --pull=false bot || docker compose build bot
docker compose up -d bot
echo "Waiting for bot container to become healthy..."
for i in $(seq 1 30); do
    st=$(docker inspect --format='{{.State.Health.Status}}' frogking-ai-shop-bot-bot-1 2>/dev/null || echo "starting")
    if [ "$st" = "healthy" ]; then
        echo "Container is HEALTHY!"
        break
    fi
    sleep 2
done
docker compose ps
echo "--- Recent Bot Logs ---"
docker compose logs --tail 12 bot
'@
    $remoteCmd = $remoteCmd.Replace("__REMOTE_DIR__", $RemoteDir)
    $remoteCmd | ssh -i $SshKey -o BatchMode=yes "${ServerUser}@${ServerHost}" "tr -d '\r' | bash -s"
    if ($LASTEXITCODE -ne 0) { throw "Remote build/deploy failed with exit code $LASTEXITCODE" }

    Write-Host "`n[4/4] Verifying live HTTPS endpoint ($HealthUrl)..." -ForegroundColor Cyan
    $health = ssh -i $SshKey -o BatchMode=yes "${ServerUser}@${ServerHost}" "curl -fsS --resolve frogking.shop:443:127.0.0.1 $HealthUrl"
    Write-Host "LIVE HEALTH: $health" -ForegroundColor Green
    Write-Host "`nDeploy complete! ($commit -> https://frogking.shop)" -ForegroundColor Green
}
finally {
    if (Test-Path $tmpArchive) {
        Remove-Item -Force $tmpArchive -ErrorAction SilentlyContinue
    }
}
