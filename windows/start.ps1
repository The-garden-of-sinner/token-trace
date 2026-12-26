<#
.SYNOPSIS
    token-trace Windows 启动器（对应 Linux 的 start.sh）
.DESCRIPTION
    幂等启动 / 停止 / 查看状态；不依赖 curl、Git Bash 或 WSL。
    默认用 python.exe + -WindowStyle Hidden 启动，而不是 pythonw.exe：
    pythonw 没有控制台，sys.stdout 为 None，trace_server.main() 里的
    print() 会直接抛 AttributeError。
.PARAMETER Action
    start（默认）| stop | restart | status | privacy-password | q
.PARAMETER Port
    服务端口，默认 8765；也可用环境变量 TRACE_PORT
.PARAMETER NoBrowser
    只起服务不开浏览器（无头 / 自动化）
.PARAMETER WorkBuddyHome
    覆盖数据目录（设置 WORKBUDDY_HOME）
.PARAMETER Token
    访问令牌，也可由环境变量 TRACE_TOKEN 提供。设置后通过环境变量 TRACE_TOKEN 传入服务进程，
    所有请求自动加 Authorization: Bearer，浏览器首访用 ?token= 种 Cookie。
    别名 ShutdownToken 保留兼容。
.EXAMPLE
    .\start.ps1
    .\start.ps1 stop
    .\start.ps1 -Port 9000 -NoBrowser
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet('start', 'stop', 'restart', 'status', 'privacy-password', 'q')]
    [string]$Action = 'start',
    [int]$Port = $(if ($env:TRACE_PORT) { [int]$env:TRACE_PORT } else { 8765 }),
    [switch]$NoBrowser,
    [string]$WorkBuddyHome,
    [Alias('ShutdownToken')]
    [string]$Token,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$QueryArgs
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
if (-not $Token -and $env:TRACE_TOKEN) { $Token = $env:TRACE_TOKEN }
if (-not $NoBrowser -and $env:TRACE_NO_BROWSER -and $env:TRACE_NO_BROWSER -notin @('0', 'false', 'False', 'FALSE')) {
    $NoBrowser = $true
}

# Windows 控制台默认 GBK，强制 Python 走 UTF-8，避免中文输出乱码
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
if ($WorkBuddyHome) { $env:WORKBUDDY_HOME = $WorkBuddyHome }

$ScriptDir = $PSScriptRoot
# 允许放在仓库根，也允许放在 windows/ 子目录
$Server = Join-Path $ScriptDir 'trace_server.py'
if (-not (Test-Path -LiteralPath $Server)) {
    $Server = Join-Path (Split-Path -Parent $ScriptDir) 'trace_server.py'
}
if (-not (Test-Path -LiteralPath $Server)) {
    throw "找不到 trace_server.py（已尝试 $ScriptDir 及其上级目录）"
}

$Base = "http://127.0.0.1:$Port"

# --- 用 HttpWebRequest 而不是 Invoke-WebRequest：绕过系统代理、不依赖 IE 引擎，
#     PowerShell 5.1 / 7 都能跑，且不会因 localhost 走代理而误判。
function Invoke-Local {
    param(
        [string]$Uri,
        [string]$Method = 'GET',
        [int]$TimeoutMs = 1000,
        [hashtable]$Headers = @{}
    )
    $useQueryTok = $false
    if ($Token -and ($Token -match '[^\x00-\x7f]')) {
        $sep = if ($Uri -match '\?') { '&' } else { '?' }
        $Uri = $Uri + $sep + 'token=' + [uri]::EscapeDataString($Token)
        $useQueryTok = $true
    }
    $req = [System.Net.HttpWebRequest]::Create($Uri)
    $req.Method = $Method
    $req.Timeout = $TimeoutMs
    $req.ReadWriteTimeout = $TimeoutMs
    $req.Proxy = $null
    if ($Token -and -not $useQueryTok -and -not $Headers.ContainsKey('Authorization')) {
        $req.Headers.Add('Authorization', "Bearer $Token")
    }
    foreach ($k in $Headers.Keys) { $req.Headers.Add($k, $Headers[$k]) }
    try {
        $resp = $req.GetResponse()
        $code = [int]$resp.StatusCode
        $server = $resp.Headers['Server']
        $sr = New-Object System.IO.StreamReader($resp.GetResponseStream(), [System.Text.Encoding]::UTF8)
        $body = $sr.ReadToEnd()
        $sr.Close(); $resp.Close()
        return @{ Code = $code; Body = $body; Server = $server }
    } catch [System.Net.WebException] {
        $errResp = $_.Exception.Response
        if ($errResp) {
            try {
                $code = [int]$errResp.StatusCode
                $server = $errResp.Headers['Server']
                return @{ Code = $code; Body = ''; Server = $server }
            } finally {
                try { $errResp.Close() } catch { }
            }
        }
        return $null
    } catch {
        return $null
    }
}

function Test-TokenTraceHeader {
    param($Server)
    return ($null -ne $Server -and $Server.ToString().StartsWith('TokenTrace/', [System.StringComparison]::OrdinalIgnoreCase))
}

function Test-PortListening {
    # 先查本机 TCP 监听表（<2ms），避免 Windows 对未监听的 127.0.0.1 端口触发 1~2s TCP SYN 重试超时。
    try {
        $props = [System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties()
        foreach ($ep in $props.GetActiveTcpListeners()) {
            if ($ep.Port -eq $Port) { return $true }
        }
        return $false
    } catch {
        return $true
    }
}

function Test-Service {
    if (-not (Test-PortListening)) { return $false }
    $r = Invoke-Local -Uri "$Base/health" -TimeoutMs 1000
    # 认 Server: TokenTrace/ + 200 + body == "ok"，避免端口被别的服务占用时误判
    return ($null -ne $r -and (Test-TokenTraceHeader $r.Server) -and $r.Code -eq 200 -and $r.Body.Trim() -eq 'ok')
}

function Test-Python38 {
    param([string]$Exe)
    if (-not $Exe -or -not (Test-Path -LiteralPath $Exe)) { return $false }
    if ($Exe -like '*\WindowsApps\python*.exe') { return $false }
    try {
        & $Exe -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 8) else 1)" 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

function Resolve-Python {
    if ($env:TRACE_PYTHON) {
        if (Test-Python38 $env:TRACE_PYTHON) { return $env:TRACE_PYTHON }
        throw "TRACE_PYTHON 指定的解释器不可用或版本低于 3.8：$($env:TRACE_PYTHON)"
    }
    foreach ($n in @('py', 'python', 'python3')) {
        $c = Get-Command $n -ErrorAction SilentlyContinue
        if (-not $c) { continue }
        $p = $c.Source
        if ((Split-Path -Leaf $p) -ieq 'py.exe') {
            try {
                $real = (& $p -3 -c "import sys; print(sys.executable)" 2>$null | Select-Object -First 1)
                if ($real -and (Test-Python38 $real.Trim())) { return $real.Trim() }
            } catch { }
            continue
        }
        if (Test-Python38 $p) { return $p }
    }
    throw '找不到 Python 3.8+。请安装 Python 3.8+ 并勾选 Add to PATH，或设置 TRACE_PYTHON。'
}

function Stop-Service {
    $h = Invoke-Local -Uri "$Base/health" -TimeoutMs 1000
    if ($null -eq $h) {
        Write-Host "未连接到端口 $Port 上的 Token 轨迹服务"
        return
    }
    if (-not (Test-TokenTraceHeader $h.Server)) {
        throw "端口 $Port 被其它服务占用（不是 Token 轨迹），拒绝停止。"
    }
    if ($h.Code -ne 200) {
        throw "端口 $Port 停止失败（HTTP $($h.Code)），请检查端口和访问令牌。"
    }
    $r = Invoke-Local -Uri "$Base/shutdown" -Method 'POST' -TimeoutMs 2000
    if ($null -ne $r -and (Test-TokenTraceHeader $r.Server) -and $r.Code -eq 200) {
        Write-Host "Token 轨迹服务已停止（$Base）"
        return
    }
    if ($null -ne $r) {
        throw "端口 $Port 停止失败（HTTP $($r.Code)），请检查端口和访问令牌。"
    }
    Write-Host "未连接到端口 $Port 上的 Token 轨迹服务"
}

function Start-Service {
    if (Test-Service) {
        Write-Host "服务已在运行，直接打开：$Base"
    } else {
        $Py = Resolve-Python
        Write-Host "正在启动 Token 轨迹服务…（$Py）"
        # 通过环境变量传递令牌，避免明文出现在进程命令行参数中，并在启动后恢复调用方环境。
        $hadPrevTok = Test-Path Env:TRACE_TOKEN
        $prevTok = $env:TRACE_TOKEN
        try {
            if ($Token) { $env:TRACE_TOKEN = $Token }
            # Start-Process -ArgumentList 会把数组用空格拼成一行，
            # 含中文/空格的脚本路径必须自己加双引号，否则会被拆成多个参数。
            $argList = @('-B', ('"{0}"' -f $Server), '--port', $Port)
            Start-Process -FilePath $Py -ArgumentList $argList -WindowStyle Hidden | Out-Null
        } finally {
            if ($hadPrevTok) { $env:TRACE_TOKEN = $prevTok } else { Remove-Item Env:TRACE_TOKEN -ErrorAction SilentlyContinue }
        }
        for ($i = 0; $i -lt 400; $i++) {
            if (Test-Service) { break }
            Start-Sleep -Milliseconds 25
        }
        if (-not (Test-Service)) {
            Write-Error "启动失败。请手动执行一次查看报错：`n  `"$Py`" -B `"$Server`" --port $Port"
            exit 1
        }
        Write-Host "服务已就绪：$Base"
    }
    if (-not $NoBrowser) {
        $openUrl = "$Base/"
        if ($Token) { $openUrl = "$Base/?token=" + [uri]::EscapeDataString($Token) }
        Start-Process $openUrl
    }
}

if ($Action -eq 'q') {
    $Py = Resolve-Python
    $Client = Join-Path (Split-Path -Parent $Server) 'core\cli.py'
    $env:TRACE_PORT = "$Port"
    if ($Token) { $env:TRACE_TOKEN = $Token }
    & $Py -B $Client @QueryArgs
    exit $LASTEXITCODE
}
if ($QueryArgs) { throw "Unexpected launcher arguments: $QueryArgs" }

switch ($Action) {
    'privacy-password' {
        $Py = Resolve-Python
        & $Py -B $Server --set-privacy-password
        exit $LASTEXITCODE
    }
    'start'   { Start-Service }
    'stop'    { Stop-Service }
    'restart' {
        Stop-Service
        for ($i = 0; $i -lt 120; $i++) {
            if (-not (Test-PortListening)) { break }
            Start-Sleep -Milliseconds 25
        }
        if (Test-PortListening) {
            throw "旧实例未在预期时间内释放端口 $Port，已取消重启。"
        }
        Start-Service
    }
    'status'  {
        if (Test-Service) {
            $r = Invoke-Local -Uri "$Base/api/health" -TimeoutMs 2000
            Write-Host "运行中：$Base"
            if ($r) { Write-Host $r.Body }
            exit 0
        } else {
            Write-Host "未运行：$Base"
            exit 1
        }
    }
}
