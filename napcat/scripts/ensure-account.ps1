param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("yunqi", "yelin", "lanling", "fengling")]
    [string]$Target,
    [switch]$ForceRestart,
    [switch]$UseChildWindow,
    [int]$TimeoutSeconds = 180,
    [int]$MaxQrAttempts = 1,
    [switch]$IgnoreLoginPause
)

$ErrorActionPreference = "Stop"
$timer = [System.Diagnostics.Stopwatch]::StartNew()
$ScriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectRoot = Split-Path -Parent $ScriptRoot
$AccountsPath = Join-Path $ProjectRoot "accounts.json"
$DataRoot = Join-Path $ProjectRoot "data"
$LogRoot = Join-Path $DataRoot ("logs\accounts\{0}" -f $Target)
$MarkerRoot = Join-Path $DataRoot "quick-login"
$ConfigureScript = Join-Path $ScriptRoot "configure-account.ps1"
$BuiltinScript = Join-Path $ScriptRoot "ensure-builtin-plugin.ps1"
$StartScript = Join-Path $ScriptRoot "start-account.ps1"
$HideScript = Join-Path $ScriptRoot "hide-account-windows.ps1"

if ($UseChildWindow) {
    $loginArguments = @("-Target", $Target, "-TimeoutSeconds", $TimeoutSeconds, "-MaxQrAttempts", $MaxQrAttempts)
    if ($ForceRestart) { $loginArguments += "-ForceRestart" }
    if ($IgnoreLoginPause) { $loginArguments += "-IgnoreLoginPause" }

    # 可见窗口只运行登录等待；NapCat 本体始终由内层入口在后台启动。
    $command = @'
$ErrorActionPreference = 'Stop'
try {{
    $Host.UI.RawUI.WindowTitle = 'QQBot NapCat login - {0}'
    & '{1}' {2}
    if ($LASTEXITCODE -ne 0) {{ throw "NapCat login exited with code $LASTEXITCODE." }}
    & '{3}' -Target '{0}'
    exit 0
}}
catch {{
    Write-Host $_.Exception.Message -ForegroundColor Red
    [void](Read-Host '按 Enter 关闭登录窗口')
    exit 1
}}
'@ -f $Target, $PSCommandPath.Replace("'", "''"), ($loginArguments -join " "), $HideScript.Replace("'", "''")
    $encodedCommand = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($command))
    $window = Start-Process -FilePath "powershell.exe" -ArgumentList @(
        "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", $encodedCommand
    ) -WindowStyle Normal -PassThru
    try {
        [void]$window.Handle
        $window.WaitForExit()
        exit $window.ExitCode
    }
    finally { $window.Dispose() }
}

$manifest = Get-Content -Path $AccountsPath -Raw -Encoding UTF8 | ConvertFrom-Json
$items = @($manifest.accounts | Where-Object { $_.target -eq $Target })
if ($items.Count -ne 1) {
    throw "NapCat target '$Target' is missing or duplicated in $AccountsPath."
}
$item = $items[0]
$account = [string]$item.qq
$port = [int]$item.oneBotPort
$webuiPort = [int]$item.napcatWebuiPort
$markerPath = Join-Path $MarkerRoot ("{0}.ready" -f $account)
$PauseRoot = Join-Path $DataRoot "login-pause"
$pausePath = Join-Path $PauseRoot ("{0}.txt" -f $account)

New-Item -ItemType Directory -Path $LogRoot -Force | Out-Null
New-Item -ItemType Directory -Path $MarkerRoot -Force | Out-Null
New-Item -ItemType Directory -Path $PauseRoot -Force | Out-Null
$timestamp = Get-Date -Format "yyyyMMdd-HHmmss"
$stdoutLog = Join-Path $LogRoot ("napcat-{0}.out.log" -f $timestamp)
$stderrLog = Join-Path $LogRoot ("napcat-{0}.err.log" -f $timestamp)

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

function Get-ProcessTreeIds {
    param(
        [int]$RootProcessId,
        [object[]]$Processes
    )

    $ids = [System.Collections.Generic.HashSet[int]]::new()
    $queue = [System.Collections.Generic.Queue[int]]::new()
    $queue.Enqueue($RootProcessId)
    while ($queue.Count -gt 0) {
        $currentId = $queue.Dequeue()
        if (-not $ids.Add($currentId)) {
            continue
        }
        foreach ($child in @($Processes | Where-Object { $_.ParentProcessId -eq $currentId })) {
            $queue.Enqueue([int]$child.ProcessId)
        }
    }
    return @($ids)
}

function Get-AccountProcessIds {
    param([switch]$RootsOnly)

    $processes = @(Get-CimInstance Win32_Process -OperationTimeoutSec 5)
    $escapedAccount = [regex]::Escape($account)
    $accountPattern = "-Account\s+['`"]?$escapedAccount['`"]?"
    $roots = @($processes | Where-Object {
        $_.CommandLine -and
        $_.CommandLine -match 'start-(napcat-)?account\.ps1' -and
        $_.CommandLine -match $accountPattern
    })
    if ($RootsOnly) {
        return @($roots | ForEach-Object { [int]$_.ProcessId })
    }
    $orphanPatternQq = "-q\s+$escapedAccount(?:\s|$)"
    $orphanPatternBoot = "NapCatWinBootHook\.dll['`"]?\s+$escapedAccount(?:\s|$)"
    $orphanRoots = @($processes | Where-Object {
        $_.CommandLine -and
        $_.CommandLine -notmatch 'watch-account-login\.ps1' -and (
            ($_.Name -eq 'QQ.exe' -and $_.CommandLine -match $orphanPatternQq) -or
            ($_.Name -eq 'NapCatWinBootMain.exe' -and (
                $_.CommandLine -match $orphanPatternBoot -or
                $_.CommandLine -match "(?:\s|['`"])$escapedAccount(?:['`"]|\s|$)"
            ))
        )
    })
    $ids = [System.Collections.Generic.HashSet[int]]::new()
    foreach ($root in @($roots) + @($orphanRoots)) {
        foreach ($processId in (Get-ProcessTreeIds -RootProcessId ([int]$root.ProcessId) -Processes $processes)) {
            [void]$ids.Add([int]$processId)
        }
    }
    return @($ids)
}

function Test-AccountConnectionReady {
    $processIds = @(Get-AccountProcessIds)
    if ($processIds.Count -eq 0) {
        return $false
    }
    $owned = [System.Collections.Generic.HashSet[int]]::new()
    foreach ($processId in $processIds) {
        [void]$owned.Add([int]$processId)
    }

    if ($item.connectionMode -eq "forward-server") {
        foreach ($listener in @(Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue)) {
            if ($owned.Contains([int]$listener.OwningProcess)) {
                return $true
            }
        }
        return $false
    }

    foreach ($connection in @(Get-NetTCPConnection -State Established -RemotePort $port -ErrorAction SilentlyContinue)) {
        if (
            $owned.Contains([int]$connection.OwningProcess) -and
            ($connection.LocalPort -eq $port -or $connection.RemotePort -eq $port)
        ) {
            return $true
        }
    }
    return $false
}

function Start-LoginWatch {
    <#
    .SYNOPSIS
    启动后台扫码监视器，拦住已在线账号掉线后的无限换码。
    .PARAMETER WatchLogPath
    当前账号的标准输出日志；后台只看二维码请求频率。
    #>
    param([string]$WatchLogPath)

    if (-not $WatchLogPath -or -not (Test-Path -LiteralPath $WatchLogPath -PathType Leaf)) {
        return
    }
    $pattern = 'watch-account-login\.ps1.*-Account\s+' + [regex]::Escape($account)
    foreach ($process in @(Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue)) {
        if ([string]$process.CommandLine -match $pattern) {
            return
        }
    }
    $watchScript = Join-Path $ScriptRoot "watch-account-login.ps1"
    $arguments = @(
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-File", ('"{0}"' -f $watchScript),
        "-Account", $account,
        "-LogPath", ('"{0}"' -f $WatchLogPath)
    )
    Start-Process -FilePath "powershell.exe" -ArgumentList $arguments -WindowStyle Hidden | Out-Null
}

function Stop-AccountProcesses {
    $processIds = @(Get-AccountProcessIds | Sort-Object -Descending -Unique)
    foreach ($processId in $processIds) {
        if ($processId -ne $PID) {
            Stop-Process -Id $processId -Force -ErrorAction SilentlyContinue
        }
    }
    foreach ($processId in $processIds) {
        if ($processId -ne $PID) {
            try {
                Wait-Process -Id $processId -Timeout 20 -ErrorAction SilentlyContinue
            }
            catch {
            }
        }
    }
}

function Get-AccountLogPath {
    <#
    .SYNOPSIS
    查找当前账号启动后生成的日志，排除上一次运行留下的登录提示。
    .PARAMETER Processes
    当前账号启动器进程，用其启动时间筛选日志。
    .OUTPUTS
    最新匹配日志的完整路径；没有匹配日志时返回空字符串。
    #>
    param([System.Diagnostics.Process[]]$Processes)

    if ($Processes.Count -eq 0) {
        return ""
    }
    $started = ($Processes | Sort-Object StartTime | Select-Object -First 1).StartTime
    $log = Get-ChildItem -LiteralPath $LogRoot -Filter "napcat-*.out.log" -File | Where-Object {
        $_.CreationTime -ge $started.AddSeconds(-2) -and $_.LastWriteTime -ge $started
    } | Sort-Object CreationTime -Descending | Select-Object -First 1
    if ($log) {
        return $log.FullName
    }
    return ""
}

function Get-NapCatLoginStatus {
    <#
    .SYNOPSIS
    只提取登录状态和二维码，避免转发日志中的私人消息。
    .PARAMETER LogPath
    当前账号的标准输出日志；可见子窗口使用 UTF-16 日志。
    .OUTPUTS
    登录状态、二维码图片路径、刷新标记、生成时间和二维码方块字符。
    #>
    param([string]$LogPath)

    $login = [pscustomobject]@{ State = "Unknown"; QrPath = ""; QrStamp = ""; QrCode = ""; QrIssuedAt = [DateTime]::MinValue; VerifyUrl = ""; ErrorMessage = "" }
    if (-not $LogPath -or -not (Test-Path -LiteralPath $LogPath -PathType Leaf)) {
        return $login
    }
    $encoding = if ($LogPath.EndsWith(".window.out.log")) { "Unicode" } else { "UTF8" }
    $lines = @(Get-Content -LiteralPath $LogPath -Encoding $encoding -Tail 160 -ErrorAction SilentlyContinue)
    $qrLines = [System.Collections.Generic.List[string]]::new()
    foreach ($line in $lines) {
        $line = $line -replace '\x1b\[[0-?]*[ -/]*[@-~]', ''
        # The official launcher pauses after QQ exits, so its live process alone is not a usable login.
        if ($line -match '^Process exited\.\s*$') {
            $login.State = "ProcessExited"
            $qrLines.Clear()
        }
        elseif ($line -match '^\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[info\].*\u8d26\u53f7\u72b6\u6001\u53d8\u66f4\u4e3a\u79bb\u7ebf\s*$') {
            $login.State = "Offline"
            $qrLines.Clear()
        }
        elseif ($line -match '^\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[info\].*\u8d26\u53f7\u72b6\u6001\u53d8\u66f4\u4e3a\u5728\u7ebf\s*$') {
            $login.State = "LoggedIn"
            $login.VerifyUrl = ""
            $login.ErrorMessage = ""
            $qrLines.Clear()
        }
        elseif (
            $line -match '^\[NapCat\] \[WebUi\] \u81ea\u52a8.*\u767b\u5f55\u6210\u529f:' -or
            $line -match '^\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[info\] \u5bc6\u7801\u56de\u9000\u767b\u5f55\u6210\u529f' -or
            $line -match '^\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[(debug|info)\] (\u672c\u8d26\u53f7\u6570\u636e/\u7f13\u5b58\u76ee\u5f55|\[Core\] \[Config\]|\[AdapterManager\])'
        ) {
            # QR login has no success message; these initialization stages run only after login.
            $login.State = "LoggedIn"
            $login.VerifyUrl = ""
            $login.ErrorMessage = ""
            $qrLines.Clear()
        }
        elseif ($line -match '(\u5bc6\u7801\u56de\u9000\u9700\u8981\u9a8c\u8bc1\u7801|\u81ea\u52a8\u5bc6\u7801\u56de\u9000\u767b\u5f55\u9700\u8981\u9a8c\u8bc1\u7801|\u9700\u8981\u9a8c\u8bc1\u7801,\s*proofWaterUrl:)') {
            $login.State = "WaitingForCaptcha"
            if ($line -match '(https?://\S+)') {
                $login.VerifyUrl = $Matches[1].Trim()
            }
            $qrLines.Clear()
        }
        elseif ($line -match '(\u5bc6\u7801\u56de\u9000\u9700\u8981\u65b0\u8bbe\u5907\u9a8c\u8bc1|\u81ea\u52a8\u5bc6\u7801\u56de\u9000\u767b\u5f55\u9700\u8981\u65b0\u8bbe\u5907\u9a8c\u8bc1|\u65b0\u8bbe\u5907\u9700\u8981\u626b\u7801\u9a8c\u8bc1,\s*jumpUrl:|\u5f02\u5e38\u8bbe\u5907\u9700\u8981\u9a8c\u8bc1,\s*jumpUrl:)') {
            $login.State = "WaitingForDeviceVerify"
            if ($line -match '(https?://\S+)') {
                $login.VerifyUrl = $Matches[1].Trim()
            }
            $qrLines.Clear()
        }
        elseif ($line -match '(\u5bc6\u7801\u56de\u9000\u767b\u5f55\u5931\u8d25|\u81ea\u52a8\u5bc6\u7801\u56de\u9000\u767b\u5f55\u5931\u8d25|\u5bc6\u7801\u56de\u9000\u767b\u5f55\u5f02\u5e38|\u81ea\u52a8\u5bc6\u7801\u56de\u9000\u767b\u5f55\u5f02\u5e38)') {
            $login.State = "PasswordLoginFailed"
            $login.ErrorMessage = $line.Trim()
            $qrLines.Clear()
        }
        elseif ($line -match '^\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[warn\] \u8bf7\u626b\u63cf') {
            # 同一张码会先出“请扫描”再出“已保存到”，只以保存事件作为一张新码。
            $login.State = "WaitingForQr"
            $qrLines.Clear()
        }
        elseif ($line -match '^\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[warn\] \u4e8c\u7ef4\u7801\u5df2\u4fdd\u5b58\u5230\s+(?<path>.+?\.png)\s*$') {
            $login.State = "WaitingForQr"
            $login.QrPath = $Matches.path.Trim()
            $login.QrStamp = $line
        }
        elseif ($line -match '^\[NapCat\] \[WebUi\] .*\u767b\u5f55\u5931\u8d25:') {
            $login.State = "QuickLoginFailed"
        }
        elseif ($line -match '^\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[error\] \[Core\] \[Login\] Login Error') {
            # 过期后 NapCat 会自行取新码；其他错误不会触发这条刷新路径。
            $login.State = if ($line -match 'ErrType:\s*1\s+ErrCode:\s*3\s*$') { "RefreshingQr" } else { "LoginFailed" }
            $qrLines.Clear()
        }
        elseif ($login.State -eq "WaitingForQr" -and $line -match '^[\u2580-\u259f ]+$' -and $line.Trim()) {
            [void]$qrLines.Add($line.TrimEnd())
        }
    }
    $login.QrCode = $qrLines -join [Environment]::NewLine
    if ($login.QrStamp -match '^(?<time>\d{2}-\d{2} \d{2}:\d{2}:\d{2})') {
        $issuedAt = [DateTime]::MinValue
        if ([DateTime]::TryParseExact($Matches.time, "MM-dd HH:mm:ss", [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::None, [ref]$issuedAt)) {
            # 日志没有年份；跨年复用旧进程时，十二月的记录属于上一年。
            if ($issuedAt -gt (Get-Date).AddDays(1)) {
                $issuedAt = $issuedAt.AddYears(-1)
            }
            $login.QrIssuedAt = $issuedAt
        }
    }
    return $login
}

function Wait-AccountReady {
    <#
    .SYNOPSIS
    等待账号所属的 OneBot 连接就绪，扫码等待不计入启动超时。
    .PARAMETER Processes
    当前账号启动器进程；进程全部退出时停止等待并报错。
    .PARAMETER LogPath
    当前标准输出日志；省略时查找复用启动器对应的日志。
    .OUTPUTS
    就绪返回 true；离线、退出、登录失败或二维码停止刷新时返回 false，由调用方恢复旧实例一次。
    #>
    param(
        [System.Diagnostics.Process[]]$Processes,
        [string]$LogPath = ""
    )

    if ($Processes.Count -eq 0) {
        throw "NapCat account $account exited before startup could be observed. Logs: $LogRoot"
    }
    foreach ($run in $Processes) {
        [void]$run.Handle
    }
    if (-not $LogPath) {
        $LogPath = Get-AccountLogPath -Processes $Processes
    }

    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    $waitingForQr = $false
    $waitingForVerify = $false
    $lastVerifyNotice = ""
    $qrStamp = ""
    $qrAttempts = 0
    $lastState = "Unknown"
    while ($true) {
        if (@($Processes | Where-Object { -not $_.HasExited }).Count -eq 0) {
            throw "NapCat account $account exited before OneBot port $port became ready. Logs: $LogRoot"
        }
        $login = Get-NapCatLoginStatus -LogPath $LogPath
        # A live OneBot socket survives QQ logout; inspect account state before accepting the port.
        if ($login.State -eq "ProcessExited") {
            Write-Host "[NapCat] $($item.label) ($account) QQ process has exited; the remaining launcher cannot provide OneBot port $port."
            return $false
        }
        if ($login.State -eq "Offline") {
            Write-Host "[NapCat] $($item.label) ($account) is logged out; its OneBot port does not indicate a valid QQ login."
            return $false
        }
        if ($login.State -eq "LoginFailed") {
            Write-Host "[NapCat] $($item.label) QQ 登录失败，当前二维码已不可用。日志：$LogPath"
            return $false
        }
        # 正常过期约两分钟就会生成下一张码；额外留一分钟，识别停止刷新的登录。
        if ($login.State -in @("WaitingForQr", "RefreshingQr") -and $login.QrIssuedAt -ne [DateTime]::MinValue -and (Get-Date) -ge $login.QrIssuedAt.AddMinutes(3)) {
            Write-Host "[NapCat] $($item.label) 的二维码已超过三分钟没有刷新，停止该账号并等待人工重新扫码。日志：$LogPath"
            Set-Content -Path $pausePath -Value (Get-Date).ToString("o") -Encoding ASCII
            Stop-AccountProcesses
            return $false
        }
        if ($login.State -in @("Unknown", "LoggedIn") -and (Test-AccountConnectionReady)) {
            return $true
        }
        if ($login.State -eq "WaitingForQr") {
            if (-not $waitingForQr) {
                $waitingForQr = $true
                if (Test-Path -LiteralPath $markerPath) {
                    Remove-Item -LiteralPath $markerPath -Force
                }
                Write-Host "[NapCat] $($item.label) ($account) requires QQ login. Scan with this account's mobile QQ and approve login. Shows $MaxQrAttempts QR code only; a second code stops the account to avoid repeated login attempts."
            }
            if ($login.QrStamp -ne $qrStamp) {
                $qrStamp = $login.QrStamp
                $qrAttempts++
                if ($qrAttempts -gt $MaxQrAttempts) {
                    # 未登录时 NapCat 每两分钟自动换码；连续失败必须停进程，否则 QQ 会把上百次登录尝试判为异常。
                    Write-Host "[NapCat] $($item.label) 需要第 $qrAttempts 张二维码，超过允许的 $MaxQrAttempts 张，停止该账号以避免 QQ 判定异常登录。请稍后手动启动并扫码。日志：$LogPath"
                    Set-Content -Path $pausePath -Value (Get-Date).ToString("o") -Encoding ASCII
                    Stop-AccountProcesses
                    return $false
                }
                if ($login.QrCode) {
                    Write-Host $login.QrCode
                }
                if ($login.QrPath) {
                    Write-Host "[NapCat] 请扫描本窗口最新显示的二维码。图片路径由多个账号共用，已打开的旧图片可能过期：$($login.QrPath)"
                }
            }
        }
        elseif ($login.State -in @("WaitingForCaptcha", "WaitingForDeviceVerify")) {
            if (-not $waitingForVerify) {
                $waitingForVerify = $true
                if (Test-Path -LiteralPath $markerPath) {
                    Remove-Item -LiteralPath $markerPath -Force
                }
            }
            $verifyNotice = "{0}|{1}" -f $login.State, $login.VerifyUrl
            if ($verifyNotice -ne $lastVerifyNotice) {
                $lastVerifyNotice = $verifyNotice
                $webuiUrl = if ($webuiPort -gt 0) { "http://127.0.0.1:$webuiPort/webui" } else { "http://127.0.0.1:6099/webui" }
                $verifyKind = if ($login.State -eq "WaitingForCaptcha") { "滑块验证码" } else { "新设备/异常设备验证" }
                Write-Host "[NapCat] $($item.label) ($account) 密码登录需要完成${verifyKind}，超时计时已暂停。"
                Write-Host "[NapCat] 请在浏览器打开该账号的 NapCat WebUI 完成验证：$webuiUrl"
                if ($login.VerifyUrl) {
                    Write-Host "[NapCat] NapCat 返回的验证链接：$($login.VerifyUrl)"
                }
                Write-Host "[NapCat] 验证完成后本窗口会自动继续启动，无需关闭。"
            }
        }
        elseif ($login.State -eq "RefreshingQr" -and $lastState -ne $login.State) {
            Write-Host "[NapCat] $($item.label) 的二维码已过期，正在等待新码；请以接下来显示的二维码为准。"
        }
        elseif ($login.State -eq "LoggedIn" -and ($waitingForQr -or $waitingForVerify)) {
            $waitingForQr = $false
            $waitingForVerify = $false
            $lastVerifyNotice = ""
            $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
            Write-Host "[NapCat] $($item.label) logged in; waiting for OneBot port $port."
        }
        elseif ($login.State -eq "PasswordLoginFailed" -and $lastState -ne $login.State) {
            Write-Host "[NapCat] $($item.label) ($account) 密码登录失败：$($login.ErrorMessage)"
            Write-Host "[NapCat] 请核对 napcat/data/login-passwords.json 中的密码配置；若 NapCat 生成兜底二维码，仍只显示 $MaxQrAttempts 张。日志：$LogPath"
        }
        elseif ($login.State -eq "QuickLoginFailed" -and $lastState -ne $login.State) {
            Write-Host "[NapCat] $($item.label) quick login failed; waiting for password login or QR code."
        }
        $lastState = $login.State
        if (-not $waitingForQr -and -not $waitingForVerify -and [DateTime]::UtcNow -ge $deadline) {
            throw "NapCat account $account did not become ready within $TimeoutSeconds seconds, excluding interactive login/verification. Last login state: $lastState. The runtime was not stopped. Logs: $LogRoot"
        }
        Start-Sleep -Seconds 1
    }
}

# 扫码失败后短时间内不自动重试，避免 QQ 把连续登录请求判为异常。
if (-not $IgnoreLoginPause -and (Test-Path -LiteralPath $pausePath)) {
    $pausedAt = [DateTime]::MinValue
    $pausedText = (Get-Content -LiteralPath $pausePath -Raw -ErrorAction SilentlyContinue)
    if (-not $pausedText -or -not [DateTime]::TryParse($pausedText.Trim(), [ref]$pausedAt)) {
        $pausedAt = (Get-Item -LiteralPath $pausePath).LastWriteTime
    }
    if ((Get-Date) -lt $pausedAt.AddMinutes(15)) {
        throw ("{0} 上次启动连续扫码未完成登录，{1:HH:mm} 前不自动重试；确认现在能扫码时加 -IgnoreLoginPause。记录：{2}" -f $item.label, $pausedAt.AddMinutes(15), $pausePath)
    }
}

if (-not $ForceRestart) {
    $readyProcessIds = @(Get-AccountProcessIds -RootsOnly | Sort-Object -Unique)
    if ($readyProcessIds.Count -gt 0) {
        $runs = @(Get-Process -Id $readyProcessIds -ErrorAction SilentlyContinue)
        $login = Get-NapCatLoginStatus -LogPath (Get-AccountLogPath -Processes $runs)
        # 只让已经就绪的账号在锁外复用；重新扫码也必须进入登录队列。
        if ($login.State -in @("Unknown", "LoggedIn") -and (Test-AccountConnectionReady)) {
            Set-Content -Path $markerPath -Value (Get-Date).ToString("o") -Encoding ASCII
            if (Test-Path -LiteralPath $pausePath) { Remove-Item -LiteralPath $pausePath -Force }
            Start-LoginWatch -WatchLogPath (Get-AccountLogPath -Processes $runs)
            Write-Host ("[NapCat] {0} ready in {1:F2}s; existing PIDs: {2}. Logs: {3}" -f `
                $item.label, $timer.Elapsed.TotalSeconds, ($readyProcessIds -join ','), $LogRoot)
            exit 0
        }
        Write-Host "[NapCat] $($item.label) 的现有连接尚未就绪，将进入登录队列检查当前登录。"
    }
}

# 新启动和已有进程的扫码等待共用登录锁，已在线账号仍可并行复用。
$loginMutex = [System.Threading.Mutex]::new($false, "Local\QQBot-NapCat-Login")
$ownsLoginMutex = $false
try {
    Write-Host "[NapCat] $($item.label) is waiting for the shared login slot. Finish any other account's QR login first."
    while (-not $ownsLoginMutex) {
        try {
            $ownsLoginMutex = $loginMutex.WaitOne(1000)
        }
        catch [System.Threading.AbandonedMutexException] {
            $ownsLoginMutex = $true
        }
    }
    # Another startup request may have restored this account while this request waited.
    if (-not $ForceRestart) {
        $readyProcessIds = @(Get-AccountProcessIds -RootsOnly | Sort-Object -Unique)
        if ($readyProcessIds.Count -gt 0) {
            $runs = @(Get-Process -Id $readyProcessIds -ErrorAction SilentlyContinue)
            if (Wait-AccountReady -Processes $runs) {
                Set-Content -Path $markerPath -Value (Get-Date).ToString("o") -Encoding ASCII
                if (Test-Path -LiteralPath $pausePath) { Remove-Item -LiteralPath $pausePath -Force }
                Start-LoginWatch -WatchLogPath (Get-AccountLogPath -Processes $runs)
                Write-Host "[NapCat] $($item.label) is ready; reused the login completed by another startup request."
                exit 0
            }
        }
    }

    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $ConfigureScript -Target $Target
    if ($LASTEXITCODE -ne 0) {
        throw "NapCat config policy failed for target '$Target'."
    }
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $BuiltinScript
    if ($LASTEXITCODE -ne 0) {
        throw "NapCat builtin plugin check failed."
    }

    if ($item.connectionMode -eq "forward-server" -and (Test-TcpPort -Port $port)) {
        $knownIds = @(Get-AccountProcessIds)
        if ($knownIds.Count -eq 0) {
            throw "OneBot port $port is already owned by an unrelated process. Use a deliberate process cleanup before retrying."
        }
    }

    Stop-AccountProcesses
    if (Test-Path $markerPath) {
        Remove-Item -Path $markerPath -Force
    }

    $arguments = @(
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-File", $StartScript,
        "-Account", $account
    )
    $process = Start-Process -FilePath "powershell.exe" -ArgumentList $arguments `
        -WindowStyle Hidden -RedirectStandardOutput $stdoutLog -RedirectStandardError $stderrLog -PassThru
    Write-Host "[NapCat] Starting $($item.label) account $account. pid=$($process.Id)"

    if (-not (Wait-AccountReady -Processes @($process) -LogPath $stdoutLog)) {
        throw "NapCat account $account stopped or logged out during startup. The runtime was not restarted again. Check its login window and logs: $LogRoot"
    }
    Set-Content -Path $markerPath -Value (Get-Date).ToString("o") -Encoding ASCII
    if (Test-Path -LiteralPath $pausePath) { Remove-Item -LiteralPath $pausePath -Force }
    Start-LoginWatch -WatchLogPath $stdoutLog
    Write-Host "[NapCat] $($item.label) is ready on OneBot port $port. PID: $($process.Id). Logs: $stdoutLog ; $stderrLog"
    exit 0
}
finally {
    if ($ownsLoginMutex) {
        $loginMutex.ReleaseMutex()
    }
    $loginMutex.Dispose()
}
