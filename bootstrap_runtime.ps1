$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$activeRuntime = Join-Path $root "runtime"
$bundle = Join-Path $root "runtime-bundled"
$temp = Join-Path $root "cache\bootstrap_tmp"

# Configure the bundled copy before making it live. Never merge it into a user's runtime.
$offline = Test-Path -LiteralPath $bundle
if ($offline) {
    if ((Test-Path -LiteralPath "$activeRuntime\python.exe" -PathType Leaf) -and
        (Test-Path -LiteralPath "$activeRuntime\Lib\site-packages\pip\__init__.py" -PathType Leaf)) {
        exit 0
    }
    if (Test-Path -LiteralPath $activeRuntime) {
        $existing = Get-Item -LiteralPath $activeRuntime -Force
        if (-not $existing.PSIsContainer -or ($existing.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
            (Get-ChildItem -LiteralPath $activeRuntime -Force | Select-Object -First 1)) {
            throw "已有 runtime 不完整，已保留原文件。请先将 runtime 改名备份，再启动助手。"
        }
    }
    foreach ($name in @("python.exe", "python311.dll", "python311.zip", "python311._pth",
                        "Lib\site-packages\pip\__init__.py", "Lib\site-packages\pip\__main__.py")) {
        if (-not (Test-Path -LiteralPath "$bundle\$name" -PathType Leaf)) {
            throw "内置运行环境缺少 $name，请重新完整解压便携包。"
        }
    }
    $runtime = $bundle
} else {
    # Source checkouts and older program-only archives still support online setup.
    $runtime = $activeRuntime
    New-Item -ItemType Directory -Path $runtime -Force | Out-Null
    New-Item -ItemType Directory -Path $temp -Force | Out-Null
}

Add-Type -AssemblyName System.IO.Compression.FileSystem

function Test-PythonZip {
    param([string]$ZipPath)
    try {
        $zip = [System.IO.Compression.ZipFile]::OpenRead($ZipPath)
        try {
            $hasPy = $false
            $buf = New-Object byte[] 65536
            foreach ($entry in $zip.Entries) {
                if ($entry.Name -ieq "python.exe") { $hasPy = $true }
                $stream = $entry.Open()
                try {
                    while ($stream.Read($buf, 0, $buf.Length) -gt 0) {}
                } finally {
                    $stream.Dispose()
                }
            }
            return $hasPy -and ($zip.Entries.Count -gt 5)
        } finally {
            $zip.Dispose()
        }
    } catch {
        return $false
    }
}

function Test-GetPipScript {
    param([string]$ScriptPath)
    try {
        $head = [System.IO.File]::ReadAllText($ScriptPath, [System.Text.Encoding]::UTF8)
        if ($head.TrimStart().StartsWith("<")) { return $false }
        if ($head -notmatch "def main\(" -and $head -notmatch "pip") { return $false }
        return $true
    } catch {
        return $false
    }
}

function Download-FromMirrors {
    param(
        [array]$Urls,
        [string]$Dest,
        [string]$Label,
        [int]$MinBytes = 1024,
        [scriptblock]$Validator = $null
    )
    foreach ($item in $Urls) {
        $name = $item.Name
        $url = $item.Url
        Write-Host "正在尝试从【$name】下载 $Label ..."
        if (Test-Path $Dest) { Remove-Item $Dest -Force -ErrorAction SilentlyContinue }
        $ok = $false
        $curl = Get-Command "curl.exe" -ErrorAction SilentlyContinue
        if ($curl) {
            & curl.exe -L --fail --progress-bar --connect-timeout 15 --max-time 240 -o $Dest $url
            if ($LASTEXITCODE -eq 0 -and (Test-Path $Dest)) { $ok = $true }
        } else {
            try {
                [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
                (New-Object Net.WebClient).DownloadFile($url, $Dest)
                if (Test-Path $Dest) { $ok = $true }
            } catch {
                $ok = $false
            }
        }
        $valid = $ok -and ((Get-Item $Dest).Length -ge $MinBytes)
        if ($valid -and $Validator) {
            $valid = & $Validator $Dest
        }
        if ($valid) {
            Write-Host "下载完成：$Label"
            return $true
        }
        if (Test-Path $Dest) { Remove-Item $Dest -Force -ErrorAction SilentlyContinue }
        Write-Host "从【$name】下载失败或校验未通过，尝试下一个源..."
    }
    return $false
}

$pyExe = Join-Path $runtime "python.exe"
if (-not $offline -and -not (Test-Path -LiteralPath $pyExe)) {
    Write-Host "=== 初次启动：正在自动下载最小 Python 3.11 运行环境（约 10 MB）==="
    $pyZip = Join-Path $temp "python-3.11.9-embed-amd64.zip"
    $pyMirrors = @(
        @{ Name = "华为云镜像"; Url = "https://mirrors.huaweicloud.com/python/3.11.9/python-3.11.9-embed-amd64.zip" },
        @{ Name = "NPMMirror 国内镜像"; Url = "https://registry.npmmirror.com/-/binary/python/3.11.9/python-3.11.9-embed-amd64.zip" },
        @{ Name = "阿里云镜像"; Url = "https://mirrors.aliyun.com/python-release/windows/python-3.11.9/python-3.11.9-embed-amd64.zip" },
        @{ Name = "Python 官方源"; Url = "https://www.python.org/ftp/python/3.11.9/python-3.11.9-embed-amd64.zip" }
    )
    if (-not (Download-FromMirrors -Urls $pyMirrors -Dest $pyZip -Label "Python 3.11.9 Embeddable" -MinBytes 5000000 -Validator { param($p) Test-PythonZip $p })) {
        Write-Error "无法下载或校验 Python 3.11 运行环境，请检查网络或代理设置。"
        exit 1
    }
    Write-Host "正在解压 Python 运行环境到 runtime\ ..."
    Expand-Archive -Path $pyZip -DestinationPath $runtime -Force
}

# Configure python311._pth so embeddable Python enables site-packages and finds app modules
$pthPath = Join-Path $runtime "python311._pth"
$pthLines = @(
    "python311.zip",
    ".",
    "Lib",
    "Lib/site-packages",
    "..",
    "import site"
)
[System.IO.File]::WriteAllText($pthPath, ($pthLines -join "`r`n") + "`r`n", [System.Text.Encoding]::ASCII)

# Write portable sitecustomize.py
$libDir = Join-Path $runtime "Lib"
New-Item -ItemType Directory -Path $libDir -Force | Out-Null
$siteCustomize = @'
"""Confine Python environment defaults for Miraa assistant lite."""
import os
import sys
_rt = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_bin = os.path.join(_rt, 'Library', 'bin')
_miraa_dll_handles = [os.add_dll_directory(p) for p in (_rt, _bin) if os.path.isdir(p)]
_old_path = os.environ.get('PATH', '')
os.environ['PATH'] = os.pathsep.join([p for p in [os.path.dirname(sys.executable), _bin, _old_path] if p])
os.environ['PYTHONNOUSERSITE'] = '1'
os.environ['HF_HUB_OFFLINE'] = '1'
os.environ['TRANSFORMERS_OFFLINE'] = '1'
os.environ['HF_HUB_DISABLE_TELEMETRY'] = '1'
os.environ['DO_NOT_TRACK'] = '1'
'@
[System.IO.File]::WriteAllText((Join-Path $libDir "sitecustomize.py"), $siteCustomize, (New-Object System.Text.UTF8Encoding $false))

if ($offline) {
    # A failed download in an older release can leave an empty directory.
    if ([IO.Directory]::Exists($activeRuntime)) {
        [IO.Directory]::Delete($activeRuntime, $false)
    }
    [IO.Directory]::Move($bundle, $activeRuntime)
    exit 0
}

$pipInit = Join-Path $runtime "Lib\site-packages\pip\__init__.py"
if (-not (Test-Path $pipInit)) {
    Write-Host "=== 正在安装 pip 包管理器 ==="
    $getPip = Join-Path $temp "get-pip.py"
    $pipScriptMirrors = @(
        @{ Name = "PyPA 官方源"; Url = "https://bootstrap.pypa.io/get-pip.py" },
        @{ Name = "GitHub 国内加速 (ghfast)"; Url = "https://ghfast.top/https://raw.githubusercontent.com/pypa/get-pip/main/public/get-pip.py" },
        @{ Name = "GitHub 国内加速 (ghproxy)"; Url = "https://mirror.ghproxy.com/https://raw.githubusercontent.com/pypa/get-pip/main/public/get-pip.py" }
    )
    if (-not (Download-FromMirrors -Urls $pipScriptMirrors -Dest $getPip -Label "get-pip.py" -MinBytes 100000 -Validator { param($p) Test-GetPipScript $p })) {
        Write-Error "无法下载 get-pip.py，请检查网络连接。"
        exit 1
    }
    & $pyExe -I -B -m py_compile $getPip
    if ($LASTEXITCODE -ne 0) {
        Remove-Item $getPip -Force -ErrorAction SilentlyContinue
        Write-Error "下载的 get-pip.py 语法校验未通过，已中断安装。"
        exit 1
    }
    $pypiMirrors = @(
        "https://pypi.tuna.tsinghua.edu.cn/simple",
        "https://pypi.mirrors.ustc.edu.cn/simple",
        "https://mirrors.aliyun.com/pypi/simple",
        "https://pypi.org/simple"
    )
    $pipOk = $false
    foreach ($idx in $pypiMirrors) {
        Write-Host "正在使用 PyPI 源安装 pip：$idx"
        & $pyExe -I $getPip --no-warn-script-location -i $idx
        if ($LASTEXITCODE -eq 0 -and (Test-Path $pipInit)) {
            $pipOk = $true
            break
        }
    }
    if (-not $pipOk) {
        Write-Error "pip 安装失败，请检查网络连接。"
        exit 1
    }
}

Remove-Item $temp -Recurse -Force -ErrorAction SilentlyContinue
Write-Host "Python 运行环境准备就绪！"
exit 0
