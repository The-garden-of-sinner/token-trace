<#
.SYNOPSIS
    为 token-trace 创建 Windows 桌面 / 开始菜单快捷方式（对应 install-desktop.sh）
.DESCRIPTION
    源码模式注册 windows/bin/tt.cmd 和隐藏窗口启动的快捷方式，移动仓库后需重新运行。
    单文件版调用同一脚本，把原有桌面和开始菜单快捷方式改为固定目录下的 BAT。
.EXAMPLE
    .\install-shortcut.ps1
    .\install-shortcut.ps1 -Remove
#>
[CmdletBinding(DefaultParameterSetName = 'Source')]
param(
    [Parameter(ParameterSetName = 'Source')] [switch]$Remove,
    [Parameter(ParameterSetName = 'Package', Mandatory = $true)] [string]$PackageRoot
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

function Update-TokenTraceUserPath {
    param([string]$Directory, [switch]$Delete)
    # 保留用户 PATH 的类型和未展开的 %变量%，不写入机器级 PATH。
    $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey('Environment')
    try {
        $raw = $key.GetValue('Path', $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        $kind = [Microsoft.Win32.RegistryValueKind]::ExpandString
        if ($null -ne $raw) { $kind = $key.GetValueKind('Path') }
        $parts = @(([string]$raw) -split ';')
        $others = @($parts | Where-Object {
            $expanded = [Environment]::ExpandEnvironmentVariables($_.Trim().Trim('"'))
            $expanded.Replace('/', '\').TrimEnd('\') -ine $Directory.TrimEnd('\')
        })
        if ($Delete) {
            if ($others.Count -eq $parts.Count) { return }
            $new = $others -join ';'
        } else {
            if ($others.Count -ne $parts.Count) { return }
            $new = if ($raw) { ([string]$raw).TrimEnd(';') + ';' + $Directory } else { $Directory }
        }
        $key.SetValue('Path', $new, $kind)
    } finally {
        $key.Close()
    }

    # 让 Explorer 启动的新终端继承新 PATH。已打开的进程仍需重开。
    try {
        if (-not ('TokenTrace.EnvironmentNotice' -as [type])) {
            Add-Type -Namespace TokenTrace -Name EnvironmentNotice -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("user32.dll", CharSet=System.Runtime.InteropServices.CharSet.Unicode)]
public static extern System.IntPtr SendMessageTimeout(System.IntPtr hwnd, uint msg, System.UIntPtr wparam, string lparam, uint flags, uint timeout, out System.UIntPtr result);
'@
        }
        $result = [UIntPtr]::Zero
        [void][TokenTrace.EnvironmentNotice]::SendMessageTimeout(
            [IntPtr]65535, 0x1a, [UIntPtr]::Zero, 'Environment', 2, 1000, [ref]$result)
    } catch {
        Write-Warning 'PATH 已保存，若新终端找不到 tt，请重新登录。'
    }
}

$Desktop = [Environment]::GetFolderPath('Desktop')
$Programs = [Environment]::GetFolderPath('Programs')
if ($PackageRoot) {
    # 旧版 BAT 在这两个位置写 Token Trace.lnk。原位更新，保留用户的其他快捷方式。
    $Name = 'Token Trace.lnk'
    $Target = Join-Path $PackageRoot 'TokenTrace.bat'
    $Arguments = ''
    $WorkDir = $PackageRoot
    $BinDir = $PackageRoot
    $IconLocation = (Join-Path $PackageRoot 'TokenTrace.ico') + ',0'
} else {
    $Name = 'Token 轨迹.lnk'
    $Programs = Join-Path $Programs 'Token Trace'
    $WorkDir = $PSScriptRoot
    $BinDir = Join-Path $WorkDir 'bin'
    $Launcher = Join-Path $WorkDir 'start.ps1'
    $Target = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    if (-not (Test-Path -LiteralPath $Target)) { $Target = (Get-Command powershell.exe).Source }
    $Arguments = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}"' -f $Launcher
    $RepoIcon = Join-Path (Split-Path -Parent $WorkDir) 'assets\TokenTrace.ico'
    $IconLocation = if (Test-Path -LiteralPath $RepoIcon) { "$RepoIcon,0" } else { 'shell32.dll,21' }
}

$Targets = @((Join-Path $Desktop $Name), (Join-Path $Programs $Name))
if ($Remove) {
    foreach ($p in $Targets) {
        if (Test-Path -LiteralPath $p) { Remove-Item -LiteralPath $p -Force }
    }
    Update-TokenTraceUserPath -Directory $BinDir -Delete
    return
}

if (-not $PackageRoot -and -not (Test-Path -LiteralPath $Launcher)) { throw "找不到 $Launcher" }
if (-not (Test-Path -LiteralPath $Target)) { throw "找不到 $Target" }
if (-not (Test-Path -LiteralPath (Join-Path $BinDir 'tt.cmd'))) { throw "找不到 tt.cmd" }
$shell = New-Object -ComObject Shell.Application
foreach ($p in $Targets) {
    $folder = Split-Path -Parent $p
    if (-not (Test-Path -LiteralPath $folder)) { New-Item -ItemType Directory -Path $folder -Force | Out-Null }
    # WScript.Shell 的 TargetPath 不接受非 ANSI 路径（中文用户名等会报 ArgumentException），
    # 改用 ShellLinkObject 写入，原生支持 Unicode。
    [System.IO.File]::WriteAllBytes($p, [byte[]]@())
    $item = $shell.NameSpace($folder).ParseName((Split-Path -Leaf $p))
    $lnk = $item.GetLink
    $lnk.Path = $Target
    $lnk.Arguments = $Arguments
    $lnk.WorkingDirectory = $WorkDir
    $lnk.Description = '一键启动本地 Token 轨迹服务并在浏览器打开'
    if ($IconLocation -match '^(.*),(-?\d+)$') {
        $lnk.SetIconLocation($Matches[1], [int]$Matches[2])
    }
    $lnk.Save()
}
Update-TokenTraceUserPath -Directory $BinDir
Write-Host '桌面和开始菜单快捷方式已更新。新终端可使用 tt。'
