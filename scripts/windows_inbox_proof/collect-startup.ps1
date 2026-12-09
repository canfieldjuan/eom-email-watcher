param(
    [Parameter(Mandatory=$true)][string]$Evidence,
    [Parameter(Mandatory=$true)][string]$DiagnosticDesktop,
    [Parameter(Mandatory=$true)][string]$Baseline,
    [Parameter(Mandatory=$true)][string]$Candidate
)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
if ($env:GITHUB_ACTIONS -ne 'true' -or $env:RUNNER_ENVIRONMENT -ne 'github-hosted') {
    throw 'This collector requires a disposable GitHub-hosted runner'
}

$arms = @(
    @{
        Name = 'baseline'
        Installer = $Baseline
        InstallerHash = '62f916e639eae293506edabf816d966ea013231483ab9d912961daf0f99da86a'
        EngineHash = 'aedcd11df8ded8a220c5d55373ee64d1c60a9d522b806e158c8be239034412d3'
    },
    @{
        Name = 'candidate'
        Installer = $Candidate
        InstallerHash = '1f2d63a360467553e305afe96d9ac072c421f6f1ce151a86537cc6486f24e557'
        EngineHash = 'fdcc5c415667350bf7d6ba2506e3202a5e6a9e8143b979ebe1c237745697a2e2'
    }
)
$profile = Join-Path $PSScriptRoot 'trace/EngineLifecycle.wprp'
$decoder = Join-Path $PSScriptRoot 'trace/EngineTrace.csproj'
$fixture = Join-Path $Evidence 'fixture'
$database = Join-Path $fixture 'inbox.sqlite3'
$config = Join-Path $fixture 'config.toml'

uv run --locked python (Join-Path $PSScriptRoot 'seed.py') $fixture |
    Set-Content -LiteralPath (Join-Path $Evidence 'seed.json')
$seed = Join-Path $Evidence 'seed.sqlite3'
Copy-Item -LiteralPath $database -Destination $seed
$seedHash = (Get-FileHash -LiteralPath $seed).Hash
$seedBytes = [IO.File]::ReadAllBytes($seed)
$configHash = (Get-FileHash -LiteralPath $config).Hash
$diagnosticHash = (Get-FileHash -LiteralPath $DiagnosticDesktop).Hash
$env:EOM_EMAIL_WATCHER_CONFIG = $config
$env:EOM_EMAIL_WATCHER_PROOF_ADMISSION_TRACE = '1'
Remove-Item Env:EOM_EMAIL_ENGINE_BIN -ErrorAction SilentlyContinue

foreach ($arm in $arms) {
    if ((Get-FileHash -LiteralPath $arm.Installer).Hash -ne $arm.InstallerHash) {
        throw "Installer identity mismatch for $($arm.Name)"
    }
    $output = Join-Path $Evidence $arm.Name
    New-Item -ItemType Directory -Path $output | Out-Null
    $installation = Join-Path $output 'installed'
    $installed = Start-Process -FilePath $arm.Installer -ArgumentList ('/S /D=' + $installation) -Wait -PassThru
    if ($installed.ExitCode -ne 0) { throw "Installer exited $($installed.ExitCode)" }
    $engine = Join-Path $installation 'eom-mail-engine.exe'
    $productionDesktop = Join-Path $installation 'eom-email-watcher-desktop.exe'
    $desktopHash = (Get-FileHash -LiteralPath $productionDesktop).Hash
    if ((Get-FileHash -LiteralPath $engine).Hash -ne $arm.EngineHash) {
        throw "Installed engine identity mismatch for $($arm.Name)"
    }
    $runtime = Join-Path $installation 'eom-mail-engine-runtime'
    if ((Test-Path -LiteralPath $runtime) -ne ($arm.Name -eq 'candidate')) {
        throw "Unexpected installed layout for $($arm.Name)"
    }
    $desktop = Join-Path $installation 'eom-email-watcher-desktop-proof.exe'
    Copy-Item -LiteralPath $DiagnosticDesktop -Destination $desktop
    $env:WEBVIEW2_USER_DATA_FOLDER = Join-Path $output 'webview'
    foreach ($suffix in @('-wal', '-shm')) {
        $transient = $database + $suffix
        if (Test-Path -LiteralPath $transient) { Remove-Item -LiteralPath $transient }
    }
    [IO.File]::WriteAllBytes($database, $seedBytes)
    if ((Get-FileHash -LiteralPath $database).Hash -ne $seedHash -or
        (Get-FileHash -LiteralPath $config).Hash -ne $configHash) {
        throw "Synthetic fixture identity mismatch for $($arm.Name)"
    }

    $stderr = Join-Path $output 'desktop-stderr.raw'
    $stdout = Join-Path $output 'desktop-stdout.raw'
    $etl = Join-Path $output 'windows-processes.etl'
    $app = $null
    try {
        & wpr.exe -start "$profile!EngineLifecycle.Light"
        try {
            $app = Start-Process -FilePath $desktop -WorkingDirectory $installation -RedirectStandardError $stderr -RedirectStandardOutput $stdout -PassThru
            $watch = [Diagnostics.Stopwatch]::StartNew()
            do {
                Start-Sleep -Milliseconds 250
                $app.Refresh()
                $refresh = @(Get-Content -LiteralPath $stderr | Where-Object {
                    $_ -match '^startup refresh: (success|engine_timeout|other_failure)$'
                })
            } until ($app.HasExited -or $refresh.Count -or $watch.Elapsed.TotalSeconds -ge 55)
            if ($refresh.Count) { Start-Sleep -Seconds 2 }
        } finally {
            & wpr.exe -stop $etl
        }
        $marks = @(Get-Content -LiteralPath $stderr | Where-Object {
            $_ -match '^startup proof: [0-9]+ [a-z_.]+ (before_spawn|spawned|stdin_dispatched|child_wait_timeout|collection_timeout|success) [0-9]+ [0-9]+ [0-9]+$'
        })
        $marks | Set-Content -LiteralPath (Join-Path $output 'host-phases.txt')
        [ordered]@{
            arm = $arm.Name
            installer_sha256 = $arm.InstallerHash
            engine_sha256 = $arm.EngineHash
            production_desktop_sha256 = $desktopHash
            diagnostic_desktop_sha256 = $diagnosticHash
            config_sha256 = $configHash
            original_database_sha256 = $seedHash
            desktop_pid = $app.Id
            refresh = @($refresh)
            image_os = $env:ImageOS
            image_version = $env:ImageVersion
        } | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $output 'launch.json')
        dotnet run --project $decoder --configuration Release --no-build -- $etl $app.Id (Join-Path $output 'engine-delay.json')
        if (-not $marks.Count) { throw "No host trace for $($arm.Name)" }
        if ((Get-FileHash -LiteralPath $engine).Hash -ne $arm.EngineHash -or
            (Get-FileHash -LiteralPath $productionDesktop).Hash -ne $desktopHash -or
            (Get-FileHash -LiteralPath $config).Hash -ne $configHash) {
            throw "Installed files changed during $($arm.Name)"
        }
        if ($arm.Name -eq 'candidate') {
            uv run --locked python -c 'import sys; from pathlib import Path; from eom_email_watcher.windows_engine_payload import verify_packaged_runtime; verify_packaged_runtime(Path(sys.argv[1]))' $engine
        }
    } finally {
        if ($null -ne $app -and -not $app.HasExited) {
            Stop-Process -InputObject $app
            $app.WaitForExit()
        }
        Remove-Item -LiteralPath $desktop
        $uninstall = Start-Process -FilePath (Join-Path $installation 'uninstall.exe') -ArgumentList '/S' -Wait -PassThru
        if ($uninstall.ExitCode -ne 0) { throw "Fixture uninstall exited $($uninstall.ExitCode)" }
    }
}
