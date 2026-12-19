param(
    [string]$Account = "",
    [switch]$NoQuickLogin
)

$ErrorActionPreference = "Stop"
try {
    [Console]::InputEncoding = [System.Text.Encoding]::UTF8
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
}
catch {
}
$chcp = Join-Path $env:WINDIR "System32\chcp.com"
if (Test-Path $chcp) {
    & $chcp 65001 | Out-Null
}

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$OneKeyRoot = Join-Path $ProjectRoot "onekey"

. (Join-Path $PSScriptRoot "qq-runtime.ps1")
$NapCatRoot = Join-Path $OneKeyRoot "napcat"
$NapCatExe = Join-Path $NapCatRoot "NapCatWinBootMain.exe"
$injectPath = Join-Path $NapCatRoot "NapCatWinBootHook.dll"
foreach ($path in @($NapCatExe, $injectPath, (Join-Path $NapCatRoot "qqnt.json"), (Join-Path $NapCatRoot "loadNapCat.js"))) {
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "NapCat runtime file is missing: $path" }
}
if ($Account -and $Account -notmatch '^\d+$') { throw "Invalid NapCat account: $Account" }

$qqRuntime = Get-ManagedQQRuntime -OneKeyRoot $OneKeyRoot
$selection = Get-Content -LiteralPath (Join-Path $OneKeyRoot "qq-runtime.json") -Raw -Encoding UTF8 | ConvertFrom-Json
$napcatVersion = Get-NapCatBundleVersion -Root $NapCatRoot
if ([string]$selection.napcat_version -ne $napcatVersion) {
    throw "Independent QQ was selected for NapCat $($selection.napcat_version), but the runtime is $napcatVersion. Run the paired updater first."
}

function Get-Utf8Md5Hex {
    param([string]$PlainText)

    $md5 = [System.Security.Cryptography.MD5]::Create()
    try {
        $bytes = [System.Text.Encoding]::UTF8.GetBytes($PlainText)
        $hash = $md5.ComputeHash($bytes)
        return ([System.BitConverter]::ToString($hash) -replace '-', '').ToLowerInvariant()
    }
    finally {
        $md5.Dispose()
    }
}

function Get-AccountPasswordMd5 {
    param(
        [string]$PasswordFilePath,
        [string]$AccountUin,
        [string]$TargetName = ""
    )

    if (-not $AccountUin -or -not (Test-Path -LiteralPath $PasswordFilePath -PathType Leaf)) {
        return $null
    }
    try {
        $raw = Get-Content -LiteralPath $PasswordFilePath -Raw -Encoding UTF8
        if ([string]::IsNullOrWhiteSpace($raw)) {
            return $null
        }
        $config = $raw | ConvertFrom-Json
    }
    catch {
        throw "Failed to parse NapCat password config '$PasswordFilePath': $($_.Exception.Message)"
    }
    if ($null -eq $config) {
        return $null
    }

    $container = $config
    if ($config.PSObject.Properties['accounts'] -and $config.accounts -is [PSCustomObject]) {
        $container = $config.accounts
    }

    $entry = $null
    foreach ($key in @($AccountUin, $TargetName)) {
        if ($key -and $container.PSObject.Properties[$key]) {
            $entry = $container.PSObject.Properties[$key].Value
            break
        }
    }
    if ($null -eq $entry) {
        return $null
    }

    if ($entry -is [string]) {
        if ($entry.Length -eq 0) {
            return $null
        }
        return Get-Utf8Md5Hex -PlainText $entry
    }

    if ($entry -is [PSCustomObject]) {
        if ($entry.PSObject.Properties['passwordMd5'] -and $entry.passwordMd5 -is [string] -and $entry.passwordMd5.Trim().Length -gt 0) {
            $md5Value = $entry.passwordMd5.Trim()
            if ($md5Value -notmatch '^[a-fA-F0-9]{32}$') {
                throw "Invalid passwordMd5 for account $AccountUin in '$PasswordFilePath' (must be 32 hex characters)."
            }
            return $md5Value.ToLowerInvariant()
        }
        if ($entry.PSObject.Properties['password'] -and $entry.password -is [string] -and $entry.password.Length -gt 0) {
            return Get-Utf8Md5Hex -PlainText $entry.password
        }
    }

    return $null
}

# 各账号可同时读取；持有到启动器退出，阻止 QQ 内置热更新原子替换选版文件。
$versionLease = [System.IO.File]::Open($qqRuntime.SelectionPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::Read)
try {
    $lockedRuntime = Get-QQRuntimeInfo -Root $qqRuntime.Root
    if ($lockedRuntime.Key -ne $qqRuntime.Key) { throw "QQ version changed before its startup lease was acquired." }
    $env:NAPCAT_PATCH_PACKAGE = Join-Path $NapCatRoot "qqnt.json"
    $env:NAPCAT_LOAD_PATH = Join-Path $NapCatRoot "loadNapCat.js"
    $env:NAPCAT_INJECT_PATH = $injectPath
    $env:NAPCAT_LAUNCHER_PATH = $NapCatExe
    $env:NAPCAT_MAIN_PATH = Join-Path $NapCatRoot "napcat.mjs"
    # NapCat starts its panel at 6099 unless told otherwise; pin it from the account manifest.
    $env:NAPCAT_WEBUI_PREFERRED_PORT = $null
    $env:NAPCAT_QUICK_PASSWORD = $null
    $env:NAPCAT_QUICK_PASSWORD_MD5 = $null
    $targetName = ""
    if ($Account) {
        $accountsPath = Join-Path $ProjectRoot "accounts.json"
        if (Test-Path -LiteralPath $accountsPath) {
            $manifest = Get-Content -LiteralPath $accountsPath -Raw -Encoding UTF8 | ConvertFrom-Json
            $entry = @($manifest.accounts | Where-Object { $_.qq -eq $Account }) | Select-Object -First 1
            if ($entry) {
                $targetName = [string]$entry.target
                if ([int]$entry.napcatWebuiPort -gt 0) {
                    $env:NAPCAT_WEBUI_PREFERRED_PORT = [string][int]$entry.napcatWebuiPort
                }
            }
        }
    }
    $bootArguments = @($qqRuntime.Exe, $injectPath)
    if ($NoQuickLogin -or -not $Account) {
        $env:NAPCAT_QUICK_ACCOUNT = $null
    }
    else {
        $env:NAPCAT_QUICK_ACCOUNT = $Account
        $bootArguments += $Account
        $passwordFile = Join-Path $ProjectRoot "data\login-passwords.json"
        $passwordMd5 = Get-AccountPasswordMd5 -PasswordFilePath $passwordFile -AccountUin $Account -TargetName $targetName
        if ($passwordMd5) {
            $env:NAPCAT_QUICK_PASSWORD_MD5 = $passwordMd5
            Write-Host "[NapCat] Loaded password login credential for account $Account from napcat/data/login-passwords.json."
        }
    }
    Write-Host "[NapCat] Using independent QQ $($qqRuntime.Key): $($qqRuntime.Exe)"
    Push-Location $NapCatRoot
    try {
        # 使用官方引导程序的公开路径参数，不执行会 pause 的桌面 QQ 启动批处理。
        & $NapCatExe @bootArguments
        $exitCode = $LASTEXITCODE
    }
    finally { Pop-Location }
}
finally {
    $env:NAPCAT_QUICK_PASSWORD = $null
    $env:NAPCAT_QUICK_PASSWORD_MD5 = $null
    $versionLease.Dispose()
}
exit $exitCode
