<#
.SYNOPSIS
    Windows entry point for MinIO provisioning; mirrors scripts/ops/minio-init.sh.

.DESCRIPTION
    The provisioning logic lives in scripts/ops/minio-init.sh. Compose mounts it
    read-only into the Linux `mc` (MinIO client) container and runs it with
    /bin/sh, so it is never executed natively on the host. This script does NOT
    re-implement the mc commands.

    Instead it performs the SAME pre-flight checks as the .sh (required
    credentials, distinct identities, medallion key/secret constraints) by
    reading OS environment variables first and then .env, matching Compose
    precedence. It then delegates the actual provisioning to
    `docker compose run --rm minio-init`, so there is a single source of truth
    for the mc commands while Windows users still get identical fail-fast
    errors.

    Requires Docker Desktop with Linux containers and Docker Compose v2.

.EXAMPLE
    scripts\ops\minio-init.ps1
#>
[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)

function Fail([string] $message) {
    [Console]::Error.WriteLine($message)
    exit 1
}

function Read-DotEnv([string] $path) {
    $map = [System.Collections.Generic.Dictionary[string, string]]::new([System.StringComparer]::Ordinal)
    if (-not (Test-Path -LiteralPath $path)) {
        return $map
    }
    foreach ($raw in [System.IO.File]::ReadAllLines($path)) {
        $line = $raw.Trim()
        if ($line.Length -eq 0 -or $line.StartsWith('#')) { continue }
        $eq = $line.IndexOf('=')
        if ($eq -lt 1) { continue }
        $key = $line.Substring(0, $eq).Trim()
        if ($key.Length -eq 0) { continue }
        $value = $line.Substring($eq + 1).Trim()
        if ($value.Length -ge 2) {
            $first = $value[0]
            $last = $value[$value.Length - 1]
            if (($first -eq '"' -and $last -eq '"') -or ($first -eq "'" -and $last -eq "'")) {
                $value = $value.Substring(1, $value.Length - 2)
            }
        }
        $map[$key] = $value
    }
    return $map
}

Push-Location $root
try {
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        Fail 'Docker is required (Docker Desktop with Linux containers).'
    }
    docker compose version *> $null
    if ($LASTEXITCODE -ne 0) {
        Fail 'Docker Compose v2 is required.'
    }

    $fileVars = Read-DotEnv (Join-Path $root '.env')
    $vars = @{}
    function Resolve-Var([string] $name) {
        if (Test-Path "Env:$name") {
            return [Environment]::GetEnvironmentVariable($name)
        }
        if ($fileVars.ContainsKey($name)) {
            return $fileVars[$name]
        }
        return ''
    }

    # Same required set and constraints as scripts/ops/minio-init.sh.
    $required = @(
        'MINIO_ROOT_USER', 'MINIO_ROOT_PASSWORD',
        'S3_ACCESS_KEY', 'S3_SECRET_KEY',
        'MEDALLION_S3_ACCESS_KEY', 'MEDALLION_S3_SECRET_KEY'
    )
    foreach ($name in $required) {
        $value = Resolve-Var $name
        if ([string]::IsNullOrEmpty($value)) {
            Fail "Missing required environment variable: $name"
        }
        $vars[$name] = $value
    }

    if ($vars['S3_ACCESS_KEY'] -eq $vars['MINIO_ROOT_USER']) {
        Fail 'S3_ACCESS_KEY must differ from MINIO_ROOT_USER'
    }
    if ($vars['MEDALLION_S3_ACCESS_KEY'] -eq $vars['MINIO_ROOT_USER']) {
        Fail 'MEDALLION_S3_ACCESS_KEY must differ from MINIO_ROOT_USER'
    }
    if ($vars['MEDALLION_S3_ACCESS_KEY'] -eq $vars['S3_ACCESS_KEY']) {
        Fail 'MEDALLION_S3_ACCESS_KEY must differ from S3_ACCESS_KEY'
    }
    if ($vars['MEDALLION_S3_SECRET_KEY'] -eq $vars['MINIO_ROOT_PASSWORD']) {
        Fail 'MEDALLION_S3_SECRET_KEY must differ from MINIO_ROOT_PASSWORD; set a dedicated medallion secret'
    }

    $medKey = $vars['MEDALLION_S3_ACCESS_KEY']
    if ($medKey -notmatch '^[A-Za-z0-9_-]+$') {
        Fail 'Invalid medallion access key'
    }
    if ($medKey.Length -lt 3 -or $medKey.Length -gt 20) {
        Fail 'MEDALLION_S3_ACCESS_KEY must be 3-20 characters'
    }
    $medSecret = $vars['MEDALLION_S3_SECRET_KEY']
    if ($medSecret.Length -lt 8 -or $medSecret.Length -gt 40) {
        Fail 'MEDALLION_S3_SECRET_KEY must be 8-40 characters; do not reuse MINIO_ROOT_PASSWORD'
    }

    if (-not (Test-Path (Join-Path $root '.env')) -and (Test-Path (Join-Path $root '.env.example'))) {
        Write-Warning 'No .env found; using OS environment variables. Copy .env.example to .env for a persistent local setup.'
    }

    Write-Host '[minio-init] Running: docker compose run --rm minio-init'
    docker compose run --rm minio-init
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
}
finally {
    Pop-Location
}
