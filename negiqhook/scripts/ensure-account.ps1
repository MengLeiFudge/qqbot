param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("yunqi", "yelin", "lanling", "fengling")]
    [string]$Target,
    [int]$TimeoutSeconds = 300,
    [switch]$IgnoreLoginPause
)

$ErrorActionPreference = "Stop"
$ScriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$NegiRoot = Split-Path -Parent $ScriptRoot
$WorkspaceRoot = Split-Path -Parent $NegiRoot
$AccountsPath = Join-Path $WorkspaceRoot "napcat\accounts.json"
$QqExe = Join-Path $NegiRoot "runtime\qq-9.9.38\Files\QQ.exe"
$LauncherJs = Join-Path $NegiRoot "source\scripts\headless_launch.js"
$PauseRoot = Join-Path $NegiRoot "data\login-pause"

if (-not (Test-Path -LiteralPath $AccountsPath)) {
    throw "Account manifest not found: $AccountsPath"
}
if (-not (Test-Path -LiteralPath $QqExe)) {
    throw "Isolated QQ 9.9.38 not found: $QqExe"
}
if (-not (Test-Path -LiteralPath $LauncherJs)) {
    throw "NegiQhook launcher not found: $LauncherJs"
}

$manifest = Get-Content -LiteralPath $AccountsPath -Raw -Encoding UTF8 | ConvertFrom-Json
$items = @($manifest.accounts | Where-Object { $_.target -eq $Target })
if ($items.Count -ne 1) {
    throw "Target '$Target' is missing or duplicated in $AccountsPath."
}
$item = $items[0]
$qq = [string]$item.qq
$wsPort = [int]$item.oneBotPort
$uiPort = [int]$item.napcatWebuiPort
$offset = $wsPort - 6200
$httpPort = $wsPort + 10
$bridgePort = 47840 + $offset
$epPort = 5140 + $offset

$instanceRoot = Join-Path $NegiRoot ("instances\{0}" -f $Target)
$profileDir = Join-Path $instanceRoot "profile"
$dataDir = Join-Path $instanceRoot "data"
$userDataDir = Join-Path $instanceRoot "user-data"
$networkFile = Join-Path $profileDir "network.json"

New-Item -ItemType Directory -Path $profileDir, $dataDir, $userDataDir, $PauseRoot -Force | Out-Null

if (-not (Test-Path -LiteralPath $networkFile)) {
    throw "NegiQhook network config missing: $networkFile"
}
$netConfig = Get-Content -LiteralPath $networkFile -Raw -Encoding UTF8 | ConvertFrom-Json
$token = [string]$netConfig.onebot.token

function Test-TcpPort {
    param([int]$Port)

    $client = [System.Net.Sockets.TcpClient]::new()
    try {
        $task = $client.ConnectAsync("127.0.0.1", $Port)
        if (-not $task.Wait(500)) {
            return $false
        }
        return $client.Connected
    }
    catch {
        return $false
    }
    finally {
        $client.Dispose()
    }
}

function Test-OneBotOnline {
    if (-not (Test-TcpPort -Port $wsPort)) {
        return $false
    }
    try {
        $headers = @{}
        if ($token) {
            $headers["Authorization"] = "Bearer $token"
        }
        $resp = Invoke-RestMethod -Uri ("http://127.0.0.1:{0}/get_status" -f $httpPort) -Headers $headers -TimeoutSec 3
        return ($resp.status -eq "ok" -and $resp.data.online -eq $true -and $resp.data.good -eq $true)
    }
    catch {
        return $false
    }
}

if (Test-OneBotOnline) {
    Write-Host "[negiqhook] $($item.label) ($qq) 已在线，复用现有 NegiQhook（ws://127.0.0.1:$wsPort）。"
    exit 0
}

if (-not $IgnoreLoginPause) {
    $blockFile = Join-Path $PauseRoot ("{0}.blocked" -f $qq)
    if (Test-Path -LiteralPath $blockFile) {
        $reason = (Get-Content -LiteralPath $blockFile -Raw -Encoding UTF8).Trim()
        Write-Host "[negiqhook] $($item.label) ($qq) 已被登录守卫锁定（$reason），跳过本次登录。" -ForegroundColor Yellow
        exit 75
    }
    $pauseFile = Join-Path $PauseRoot ("{0}.txt" -f $qq)
    if (Test-Path -LiteralPath $pauseFile) {
        $rawTime = (Get-Content -LiteralPath $pauseFile -Raw -Encoding UTF8).Trim()
        $parsed = [DateTimeOffset]::MinValue
        if (-not [DateTimeOffset]::TryParse($rawTime, [ref]$parsed) -or ([DateTimeOffset]::UtcNow - $parsed).TotalMinutes -lt 15) {
            Write-Host "[negiqhook] $($item.label) ($qq) 处于 15 分钟扫码冷却中，跳过本次登录。" -ForegroundColor Yellow
            exit 75
        }
    }
}

$node = Get-Command node.exe -ErrorAction SilentlyContinue
if ($null -eq $node) {
    $node = Get-Command node -ErrorAction SilentlyContinue
}
if ($null -eq $node) {
    throw "node.exe not found on PATH."
}

Write-Host "[negiqhook] 正在启动 $($item.label) ($qq)，OneBot WS=$wsPort HTTP=$httpPort 调试页=$uiPort ..."
$launchArgs = @(
    $LauncherJs,
    "--exe", $QqExe,
    "--uin", $qq,
    "--profile", $profileDir,
    "--data", $dataDir,
    "--user-data", $userDataDir,
    "--port", [string]$bridgePort,
    "--force",
    "--start-endpoint",
    "--allow-untested",
    "--protocol", "onebot",
    "--ep-port", [string]$epPort,
    "--ob-port", [string]$httpPort,
    "--ob-ws-port", [string]$wsPort,
    "--ui-port", [string]$uiPort,
    "--wait", [string]$TimeoutSeconds,
    "--detach"
)

& $node.Source @launchArgs
$exitCode = $LASTEXITCODE
if ($exitCode -ne 0) {
    Write-Host "[negiqhook] $($item.label) ($qq) 登录未完成，退出码：$exitCode。" -ForegroundColor Yellow
    exit $exitCode
}

$deadline = [DateTime]::UtcNow.AddSeconds(20)
while ([DateTime]::UtcNow -lt $deadline) {
    if (Test-OneBotOnline) {
        Write-Host "[negiqhook] $($item.label) ($qq) 就绪（ws://127.0.0.1:$wsPort）。"
        exit 0
    }
    Start-Sleep -Milliseconds 500
}

Write-Host "[negiqhook] $($item.label) ($qq) 启动器已返回，但 OneBot 状态未在 20 秒内就绪。" -ForegroundColor Yellow
exit 1
