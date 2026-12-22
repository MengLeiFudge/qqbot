param(
    [Parameter(Position = 0)]
    [ValidateSet("all", "yunqi", "yelin", "lanling", "fengling")]
    [string]$Target = "all",
    [switch]$ForceRestart,
    [switch]$SkipInstall,
    [int]$TimeoutSeconds = 240,
    [switch]$AccountWorker,
    [ValidateSet("all", "negiqhook", "napcat", "framework")]
    [string]$Phase = "all",
    [switch]$NoPauseOnFailure,
    [string]$WindowTitle = ""
)

$ErrorActionPreference = "Stop"
$timer = [System.Diagnostics.Stopwatch]::StartNew()
$ScriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$WorkspaceRoot = Split-Path -Parent $ScriptRoot
$AccountsPath = Join-Path $WorkspaceRoot "napcat\accounts.json"
$NegiEnsureScript = Join-Path $WorkspaceRoot "negiqhook\scripts\ensure-account.ps1"



function Invoke-PowerShellScript {
    param(
        [string]$Path,
        [string[]]$Arguments,
        [string]$Label,
        [switch]$WaitForLogin,
        [switch]$CaptureOutput
    )

    if (-not (Test-Path $Path)) {
        throw "$Label script not found: $Path"
    }
    $invokeArguments = @(
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-File", ('"{0}"' -f $Path)
    ) + $Arguments
    $start = @{
        FilePath = "powershell.exe"
        ArgumentList = $invokeArguments
        PassThru = $true
    }
    # 框架启动的输出落盘，失败时能拿到真实报错；NapCat 启动保持实时输出以便扫码。
    $stdoutLog = ""
    $stderrLog = ""
    if ($CaptureOutput) {
        $safeLabel = $Label -replace '[\\/:*?"<>|]', '-'
        $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
        $stdoutLog = Join-Path $WorkspaceRoot ("logs\startup\{0}-{1}.out.log" -f $safeLabel, $stamp)
        $stderrLog = Join-Path $WorkspaceRoot ("logs\startup\{0}-{1}.err.log" -f $safeLabel, $stamp)
        New-Item -ItemType Directory -Path (Split-Path -Parent $stdoutLog) -Force | Out-Null
        $start.WindowStyle = "Hidden"
        $start.RedirectStandardOutput = $stdoutLog
        $start.RedirectStandardError = $stderrLog
    }
    else {
        $start.NoNewWindow = $true
    }
    $process = Start-Process @start
    # Windows PowerShell 5.1 loses ExitCode for fast children unless their handle is opened before exit.
    [void]$process.Handle
    if ($WaitForLogin) {
        # NapCat owns the startup timeout and suspends it while QQ requires a QR scan.
        $process.WaitForExit()
    }
    elseif (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
        throw "$Label startup command timed out after $TimeoutSeconds seconds; PID: $($process.Id). The runtime was not stopped."
    }
    $exitCode = $process.ExitCode
    $process.Dispose()
    if ($exitCode -ne 0) {
        if ($CaptureOutput) {
            Write-Host "[qqbot] $Label 输出日志：$stdoutLog ; $stderrLog" -ForegroundColor Yellow
            foreach ($logPath in @($stdoutLog, $stderrLog)) {
                if ($logPath -and (Test-Path -LiteralPath $logPath)) {
                    Get-Content -LiteralPath $logPath -Tail 40 | ForEach-Object { Write-Host "  $_" }
                }
            }
        }
        throw "$Label failed with exit code $exitCode."
    }
}

function Invoke-FrameworkStart {
    param([object]$Account)

    if ($null -eq $Account.framework) {
        throw "Target '$($Account.target)' has no framework start contract."
    }
    $startPath = Join-Path $WorkspaceRoot ([string]$Account.framework.startScript)
    $arguments = @('-ProjectRoot', ('"{0}"' -f (Join-Path $WorkspaceRoot ([string]$Account.framework.root))))
    if ($ForceRestart) {
        $arguments += "-ForceRestart"
    }
    if ($SkipInstall) {
        $arguments += "-SkipInstall"
    }
    Invoke-PowerShellScript -Path $startPath -Arguments $arguments -Label ([string]$Account.framework.name) -CaptureOutput
}

function Invoke-ProtocolStart {
    param([object]$Account)

    $arguments = @(
        "-Target", [string]$Account.target,
        "-TimeoutSeconds", [string]$TimeoutSeconds
    )
    Invoke-PowerShellScript -Path $NegiEnsureScript -Arguments $arguments -Label ("NegiQhook/{0}" -f $Account.target) -WaitForLogin
}

function Wait-OneBotPeer {
    param(
        [object]$Account,
        [int]$Timeout
    )

    $port = [int]$Account.oneBotPort
    $deadline = [DateTime]::UtcNow.AddSeconds($Timeout)
    $network = [System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties()
    while ([DateTime]::UtcNow -lt $deadline) {
        $connections = @($network.GetActiveTcpConnections() | Where-Object {
            $_.State -eq [System.Net.NetworkInformation.TcpState]::Established -and
            ($_.LocalEndPoint.Port -eq $port -or $_.RemoteEndPoint.Port -eq $port)
        })
        if ($connections.Count -gt 0) {
            Write-Host "[qqbot] $($Account.label) OneBot peer is connected on port $port."
            return
        }
        Start-Sleep -Milliseconds 250
    }
    throw "$($Account.label) did not establish its OneBot connection on port $port within $Timeout seconds."
}

function Invoke-AccountStart {
    param(
        [object]$Account,
        [ValidateSet("all", "negiqhook", "napcat", "framework")]
        [string]$WorkerPhase = "all"
    )

    if ($WorkerPhase -in @("negiqhook", "napcat")) {
        Write-Host "[qqbot] Ensuring NegiQhook for $($Account.label) ($($Account.qq))."
        Invoke-ProtocolStart -Account $Account
        return ("{0}({1}) negiqhook onebot={2}" -f $Account.label, $Account.qq, $Account.oneBotPort)
    }
    if ($WorkerPhase -eq "framework") {
        Write-Host "[qqbot] Starting $($Account.label) ($($Account.qq)) via $($Account.framework.name)."
        Invoke-FrameworkStart -Account $Account
        Wait-OneBotPeer -Account $Account -Timeout $TimeoutSeconds
        return ("{0}({1}) framework={2} onebot={3}" -f $Account.label, $Account.qq, $Account.framework.name, $Account.oneBotPort)
    }

    Write-Host "[qqbot] Starting $($Account.label) ($($Account.qq)) via $($Account.framework.name)."
    if ($Account.connectionMode -eq "reverse-client") {
        Invoke-FrameworkStart -Account $Account
        Invoke-ProtocolStart -Account $Account
    }
    elseif ($Account.connectionMode -eq "forward-server") {
        Invoke-ProtocolStart -Account $Account
        Invoke-FrameworkStart -Account $Account
    }
    else {
        throw "Unsupported connection mode '$($Account.connectionMode)' for target '$($Account.target)'."
    }

    Wait-OneBotPeer -Account $Account -Timeout $TimeoutSeconds
    return ("{0}({1}) framework={2} onebot={3}" -f $Account.label, $Account.qq, $Account.framework.name, $Account.oneBotPort)
}

function Start-AccountWorker {
    param(
        [object]$Account,
        [ValidateSet("all", "negiqhook", "napcat", "framework")]
        [string]$WorkerPhase = "all",
        [switch]$Hidden
    )

    $title = "QQBot-$($Account.label)-$($Account.qq)"
    $arguments = @(
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-File", ('"{0}"' -f $PSCommandPath),
        "-Target", [string]$Account.target,
        "-TimeoutSeconds", [string]$TimeoutSeconds,
        "-AccountWorker",
        "-Phase", $WorkerPhase,
        "-WindowTitle", $title
    )
    if ($ForceRestart) {
        $arguments += "-ForceRestart"
    }
    if ($SkipInstall) {
        $arguments += "-SkipInstall"
    }
    if ($NoPauseOnFailure -or $Hidden) {
        $arguments += "-NoPauseOnFailure"
    }

    $windowStyle = if ($Hidden) { "Hidden" } else { "Normal" }
    $process = Start-Process `
        -FilePath "powershell.exe" `
        -ArgumentList $arguments `
        -WorkingDirectory $WorkspaceRoot `
        -WindowStyle $windowStyle `
        -PassThru
    # Keep ExitCode available when an already-ready account worker closes immediately.
    [void]$process.Handle
    $phaseLabel = if ($WorkerPhase -eq "all") { "startup" } else { $WorkerPhase }
    Write-Host "[qqbot] Opened $($Account.label) $phaseLabel worker. PID: $($process.Id)."
    return [pscustomobject]@{
        Account = $Account
        Process = $process
        Phase = $WorkerPhase
    }
}

function Wait-AccountWorkers {
    <#
    .SYNOPSIS
    等待每个已打开的账号窗口退出，收集失败后统一交给主窗口处理。
    #>
    param([object[]]$Workers)

    $failures = [System.Collections.Generic.List[string]]::new()
    $pending = [System.Collections.Generic.List[object]]::new()
    foreach ($worker in $Workers) {
        $pending.Add($worker)
    }
    # 扫码由账号窗口等待；主窗口的生命周期覆盖所有已打开的账号窗口。
    while ($pending.Count -gt 0) {
        for ($i = $pending.Count - 1; $i -ge 0; $i--) {
            $worker = $pending[$i]
            if (-not $worker.Process.WaitForExit(0)) {
                continue
            }
            $exitCode = $worker.Process.ExitCode
            Write-Host "[qqbot] $($worker.Account.label) startup window exited with code $exitCode."
            if ($exitCode -ne 0) {
                [void]$failures.Add("$($worker.Account.label)=$exitCode")
            }
            $worker.Process.Dispose()
            $pending.RemoveAt($i)
        }
        if ($pending.Count -gt 0) {
            Start-Sleep -Milliseconds 100
        }
    }
    if ($failures.Count -gt 0) {
        throw "Account startup worker failed: $($failures -join ', ')."
    }
}

$startupLog = ""
$transcriptStarted = $false
try {
    $logRoot = Join-Path $WorkspaceRoot "logs\startup"
    New-Item -ItemType Directory -Path $logRoot -Force | Out-Null
    $role = if ($AccountWorker) { $Target } else { "main-$Target" }
    $startupLog = Join-Path $logRoot ("start-{0}-{1}-{2}.log" -f $role, (Get-Date -Format "yyyyMMdd-HHmmss"), $PID)
    Start-Transcript -LiteralPath $startupLog | Out-Null
    $transcriptStarted = $true
    Write-Host "[qqbot] 启动日志：$startupLog"

    if (-not (Test-Path $AccountsPath)) {
        throw "Account manifest not found: $AccountsPath"
    }
    if (-not (Test-Path $NegiEnsureScript)) {
        throw "NegiQhook account launcher not found: $NegiEnsureScript"
    }
    $manifest = Get-Content -Path $AccountsPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($Target -eq "all") {
        $accounts = @($manifest.accounts | Where-Object { $_.autoStart -eq $true })
    }
    else {
        $accounts = @($manifest.accounts | Where-Object { $_.target -eq $Target })
    }
    if ($accounts.Count -eq 0) {
        throw "No account is configured for target '$Target'."
    }

    if ($AccountWorker) {
        if ($Target -eq "all" -or $accounts.Count -ne 1) {
            throw "Account worker mode requires exactly one account target."
        }
        if ($WindowTitle) {
            try {
                $Host.UI.RawUI.WindowTitle = $WindowTitle
            }
            catch {
            }
        }

        $summary = Invoke-AccountStart -Account $accounts[0] -WorkerPhase $Phase
        Write-Host "[qqbot] READY $summary"
        Write-Host ("[qqbot] $Target ($Phase) ready in {0:F2}s. Closing this window." -f $timer.Elapsed.TotalSeconds)
    }
    else {
        Write-Host "[qqbot] Starting target '$Target'."
        $loginFailures = [System.Collections.Generic.List[string]]::new()
        $frameworkFailures = [System.Collections.Generic.List[string]]::new()
        $readyAccounts = [System.Collections.Generic.List[object]]::new()
        $canPipeline = @($accounts | Where-Object { $_.connectionMode -ne "forward-server" }).Count -eq 0
        if ($canPipeline) {
            Write-Host "[qqbot] 阶段 1/2：按顺序串行确认各账号 NegiQhook 登录就绪。"
            foreach ($account in $accounts) {
                try {
                    $worker = Start-AccountWorker -Account $account -WorkerPhase "negiqhook"
                    # 串行登录：前一个账号扫码完成、OneBot 就绪后，才处理下一个账号。
                    Wait-AccountWorkers -Workers @($worker)
                    [void]$readyAccounts.Add($account)
                }
                catch {
                    [void]$loginFailures.Add("$($account.label)($($account.qq)): $($_.Exception.Message)")
                    Write-Host "[qqbot] $($account.label) ($($account.qq)) NegiQhook 登录失败，继续处理其余账号：$($_.Exception.Message)" -ForegroundColor Yellow
                }
            }
            if ($readyAccounts.Count -eq 0) {
                throw "所有账号 NegiQhook 登录均未就绪：$($loginFailures -join '; ')."
            }

            Write-Host "[qqbot] 阶段 2/2：按账号顺序错峰启动已就绪账号的 MaiBot 并等待连接就绪。"
            # MaiBot 启动后立即清理图片，之后从每次完成时起计时。只为新启动的实例留出清理时间。
            $cleanupSpacingSeconds = 75
            $nextStart = [DateTime]::MinValue
            $startedAccounts = [System.Collections.Generic.List[object]]::new()
            foreach ($account in $readyAccounts) {
                $root = Join-Path $WorkspaceRoot ([string]$account.framework.root)
                $pidFile = Join-Path $root '.runtime\maibot.pid'
                $previous = if (Test-Path -LiteralPath $pidFile) { (Get-Item -LiteralPath $pidFile).LastWriteTimeUtc }
                try {
                    $remaining = ($nextStart - [DateTime]::UtcNow).TotalMilliseconds
                    if ($remaining -gt 0) {
                        Start-Sleep -Milliseconds ([int][Math]::Ceiling($remaining))
                    }
                    $worker = Start-AccountWorker -Account $account -WorkerPhase "framework" -Hidden
                    Wait-AccountWorkers -Workers @($worker)
                    [void]$startedAccounts.Add($account)
                }
                catch {
                    [void]$frameworkFailures.Add("$($account.label): $($_.Exception.Message)")
                    Write-Host "[qqbot] 无法启动 $($account.label) 的框架任务：$($_.Exception.Message)" -ForegroundColor Red
                    if ($ForceRestart) { break }
                }
                if (Test-Path -LiteralPath $pidFile) {
                    $started = (Get-Item -LiteralPath $pidFile).LastWriteTimeUtc
                    if ($started -ne $previous) {
                        $nextStart = $started.AddSeconds($cleanupSpacingSeconds)
                    }
                }
            }
            if ($frameworkFailures.Count -gt 0) {
                throw "Account framework startup failed: $($frameworkFailures -join '; ')."
            }
            $accounts = @($startedAccounts)
        }
        else {
            Write-Host "[qqbot] 正在按顺序打开账号窗口；每个账号登录就绪后才打开下一个。"
            foreach ($account in $accounts) {
                try {
                    $worker = Start-AccountWorker -Account $account -WorkerPhase "all"
                    Wait-AccountWorkers -Workers @($worker)
                    [void]$readyAccounts.Add($account)
                }
                catch {
                    [void]$loginFailures.Add("$($account.label)($($account.qq)): $($_.Exception.Message)")
                    Write-Host "[qqbot] $($account.label) 启动失败，继续处理其余账号：$($_.Exception.Message)" -ForegroundColor Yellow
                }
            }
            if ($readyAccounts.Count -eq 0) {
                throw "所有账号启动失败：$($loginFailures -join '; ')."
            }
            $accounts = @($readyAccounts)
        }

        Write-Host ("[qqbot] Target '$Target' finished in {0:F2}s." -f $timer.Elapsed.TotalSeconds)
        foreach ($account in $accounts) {
            $summary = "{0}({1}) framework={2} onebot={3}" -f $account.label, $account.qq, $account.framework.name, $account.oneBotPort
            Write-Host "[qqbot] READY $summary" -ForegroundColor Green
        }
        if ($loginFailures.Count -gt 0) {
            Write-Host "[qqbot] 以下账号未登录成功：" -ForegroundColor Yellow
            foreach ($item in $loginFailures) {
                Write-Host "  - $item" -ForegroundColor Yellow
            }
        }
    }
    exit 0
}
catch {
    Write-Host "[qqbot] Startup failed: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host $_.InvocationInfo.PositionMessage
    Write-Host "[qqbot] 启动日志：$startupLog"
    if (-not $NoPauseOnFailure) {
        [void](Read-Host "按 Enter 关闭此窗口")
    }
    exit 1
}
finally {
    if ($transcriptStarted) {
        Stop-Transcript | Out-Null
    }
}
