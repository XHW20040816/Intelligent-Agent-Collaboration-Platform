# IACP 公网演示隧道一键启动（Windows）
#
# 免费套餐额度为 2 条隧道，默认只暴露后端(8000)与前端(5173)；
# Agent(8001-8004) 为平台内部服务，不对外，需 VIP 套餐时在 cpolar.yml 中放开注释。
#
# 用法：
#   $env:CPOLAR_AUTHTOKEN = "<token>"
#   .\start_tunnels.ps1            # 复用已有配置或按模板渲染 -> 启动 -> 输出公网地址
#   .\start_tunnels.ps1 -DryRun    # 只校验端口与配置
#   .\start_tunnels.ps1 -Stop      # 停止 cpolar 进程
#   .\start_tunnels.ps1 -ForceRender  # 强制按模板重写配置（旧文件备份 .bak）
param(
    [string]$Token = $env:CPOLAR_AUTHTOKEN,
    [int]$BackendPort = $(if ($env:IACP_BACKEND_PORT) { [int]$env:IACP_BACKEND_PORT } else { 8000 }),
    [switch]$DryRun,
    [switch]$Stop,
    [switch]$ForceRender
)

$ErrorActionPreference = 'Continue'
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$Repo = Resolve-Path (Join-Path $Here '..\..')
$CpolarConfig = Join-Path $env:USERPROFILE '.cpolar\cpolar.yml'
$LogFile = Join-Path $Here 'cpolar.stdout.log'
$UrlFile = Join-Path $Here 'public_urls.json'

# 必开：后端 + 前端（后端端口可用 -BackendPort 或 IACP_BACKEND_PORT 覆盖，默认 8000）
$Required = @(
    @{ Name = 'iacp-backend';  Port = $BackendPort; Label = '后端 FastAPI' },
    @{ Name = 'iacp-frontend'; Port = 5173; Label = '前端 Vite' }
)
# 可选（VIP 套餐放开）：四类 Agent
$Optional = @(
    @{ Name = 'iacp-code-agent';   Port = 8001; Label = 'CodeAgent' },
    @{ Name = 'iacp-test-agent';   Port = 8002; Label = 'TestAgent' },
    @{ Name = 'iacp-review-agent'; Port = 8003; Label = 'ReviewAgent' },
    @{ Name = 'iacp-doc-agent';    Port = 8004; Label = 'DocAgent' }
)

if ($Stop) {
    Get-Process -Name cpolar -ErrorAction SilentlyContinue | Stop-Process -Force
    Write-Output '已停止 cpolar 进程；若要关闭服务：cpolar service stop'
    return
}

# ---------- 1. 定位 cpolar ----------
$Cpolar = $null
$cmd = Get-Command cpolar -ErrorAction SilentlyContinue
if ($cmd) { $Cpolar = $cmd.Source }
foreach ($p in @(
        'C:\cpolar\cpolar.exe',
        "$env:ProgramFiles\cpolar\cpolar.exe",
        "${env:ProgramFiles(x86)}\cpolar\cpolar.exe",
        "$env:LOCALAPPDATA\cpolar\cpolar.exe",
        "$env:USERPROFILE\cpolar\cpolar.exe")) {
    if (-not $Cpolar -and (Test-Path -LiteralPath $p)) { $Cpolar = $p }
}
if (-not $Cpolar) {
    Write-Output '未检测到 cpolar 客户端。安装步骤：'
    Write-Output '  1) 注册：https://www.cpolar.com'
    Write-Output '  2) 下载：https://www.cpolar.com/download → cpolar.exe 放入 PATH 或 C:\cpolar\'
    Write-Output '  3) 管理员执行：cpolar service install; cpolar service start'
    if (-not $DryRun) { exit 2 }
} else {
    Write-Output "cpolar: $Cpolar"
    (cpolar version) | Write-Output
}

# ---------- 2. 复用或渲染配置 ----------
$useExisting = $false
if ((Test-Path -LiteralPath $CpolarConfig) -and -not $ForceRender) {
    $raw = Get-Content -LiteralPath $CpolarConfig -Raw
    $ports = [regex]::Matches($raw, '(?m)^\s*addr:\s*(\d+)') | ForEach-Object { [int]$_.Groups[1].Value }
    $hasToken = [regex]::IsMatch($raw, '(?m)^\s*authtoken:\s*\S{20,}')
    if ($ports -contains $BackendPort -and $ports -contains 5173 -and $hasToken) {
        $useExisting = $true
        Write-Output "已有配置含 $BackendPort/5173 与 authtoken，直接复用：$CpolarConfig"
    } else {
        Write-Output "已有配置不完整（端口: $($ports -join ',')），将按模板重写（旧文件备份 .bak）。"
    }
}

if (-not $useExisting) {
    if (-not $Token -and -not $DryRun) {
        Write-Output '缺少 authtoken：$env:CPOLAR_AUTHTOKEN = "<token>"（https://dashboard.cpolar.com/auth）'
        exit 3
    }
    $yaml = (Get-Content -LiteralPath (Join-Path $Here 'cpolar.yml.example') -Raw).Replace('__AUTHTOKEN__', ($Token ?? '__AUTHTOKEN__'))
    if ($BackendPort -ne 8000) {
        $yaml = [regex]::Replace($yaml, '(?m)^(\s*addr:\s*)8000\b', ('${1}' + $BackendPort))
    }
    if ($DryRun) {
        Write-Output '[DryRun] 将渲染 2 条隧道（8000/5173），但不写配置。'
    } else {
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $CpolarConfig) | Out-Null
        if (Test-Path -LiteralPath $CpolarConfig) { Copy-Item -LiteralPath $CpolarConfig -Destination "$CpolarConfig.bak" -Force }
        Set-Content -LiteralPath $CpolarConfig -Value $yaml -Encoding utf8
        Write-Output "配置已写入：$CpolarConfig"
    }
}

# ---------- 3. 端口检查 ----------
$down = @()
foreach ($s in $Required) {
    if (-not (Test-NetConnection -ComputerName 127.0.0.1 -Port $s.Port -InformationLevel Quiet -WarningAction SilentlyContinue)) {
        $down += "$($s.Label)($($s.Port))"
    }
}
if ($down.Count -gt 0) {
    Write-Output ('本地未监听：' + ($down -join '、'))
    Write-Output '  Agent：python iacp/launch_agents.py'
    Write-Output '  后端： iacp\backend\venv\Scripts\python -m uvicorn app.main:app --port 8000'
    Write-Output '  前端： cd iacp\frontend; npm run dev'
}

if ($DryRun) {
    Write-Output '--- 隧道映射（免费套餐 2 条） ---'
    ($Required | ForEach-Object { "  {0,-16} -> 127.0.0.1:{1}" -f $_.Name, $_.Port }) | Write-Output
    Write-Output '  （Agent 8001-8004 仅内网，VIP 套餐可在 cpolar.yml 放开）'
    return
}

# ---------- 4. 启动 ----------
if (Test-Path $LogFile) { Remove-Item $LogFile -Force }
Write-Output '启动 cpolar start-all ...'
Start-Process -FilePath $Cpolar -ArgumentList 'start-all' `
    -RedirectStandardOutput $LogFile -RedirectStandardError "$LogFile.err" -NoNewWindow | Out-Null
Start-Sleep -Seconds 8

# ---------- 5. 解析（优先读 cpolar 本地面板 4040，stdout 仅兜底） ----------
$map = @{}
$src = ''
for ($i = 0; $i -lt 10 -and $map.Count -eq 0; $i++) {
    try {
        $html = (Invoke-WebRequest -Uri 'http://127.0.0.1:4040/' -UseBasicParsing -TimeoutSec 5).Content
        $json = [regex]::Match($html, 'window\.data\s*=\s*JSON\.parse\("((?:[^"\\]|\\.)*)"\)')
        if ($json.Success) {
            $payload = [regex]::Unescape($json.Groups[1].Value) -replace '\\(["\\])', '$1'
            $obj = $payload | ConvertFrom-Json
            foreach ($t in $obj.UiState.Tunnels) {
                $pm = [regex]::Match([string]$t.LocalAddr, ':(\d+)$')
                if (-not $pm.Success) { continue }
                $port = [int]$pm.Groups[1].Value
                $url = [string]$t.PublicUrl
                if ($url -notlike 'https://*') { continue }
                if (-not $map.ContainsKey($port)) { $map[$port] = $url }
            }
            if ($map.Count -gt 0) { $src = 'http://127.0.0.1:4040（cpolar 本地面板）' }
        }
    } catch { }
    if ($map.Count -eq 0) { Start-Sleep -Seconds 2 }
}

if ($map.Count -eq 0) {
    # 兜底：解析 start-all 的控制台输出
    $text = ''
    foreach ($f in @($LogFile, "$LogFile.err")) {
        if (Test-Path $f) { $text += (Get-Content -LiteralPath $f -Raw) }
    }
    foreach ($line in ($text -split "`r?`n")) {
        $m = [regex]::Match($line, 'Forwarding\s+https?://(\S+)\s+->\s+(?:http://)?(?:localhost|127\.0\.0\.1):(\d+)')
        if ($m.Success) {
            $url = 'https://' + $m.Groups[1].Value
            $port = [int]$m.Groups[2].Value
            if (-not $map.ContainsKey($port)) { $map[$port] = $url }
        }
    }
    if ($map.Count -gt 0) { $src = 'cpolar 控制台输出' }
}

if ($map.Count -eq 0) {
    Write-Output '未解析到公网地址。'
    Write-Output '  1) 打开 http://127.0.0.1:4040 看 Tunnel 列表是否为空'
    Write-Output '  2) 检查 token 是否有效：cpolar config 里 authtoken 是否为最新'
    Write-Output '  3) 免费套餐隧道数上限为 2，多余隧道会被服务端拒绝'
    if (Test-Path $LogFile) { Write-Output '  cpolar 日志：' + $LogFile }
    exit 4
}
Write-Output "地址来源：$src"

$rows = @()
foreach ($s in ($Required + $Optional)) {
    if ($map.ContainsKey($s.Port)) {
        $rows += [pscustomobject]@{ tunnel = $s.Name; label = $s.Label; local = "127.0.0.1:$($s.Port)"; url = $map[$s.Port] }
    }
}
$rows | Format-Table -AutoSize | Out-String | Write-Output
$rows | ConvertTo-Json -Depth 3 | Set-Content -LiteralPath $UrlFile -Encoding utf8
Write-Output "公网地址已保存：$UrlFile"

# 免误用：隧道直连的是 uvicorn 与 Vite 开发服务器，中间没有 nginx，
# 入口层的限流（auth 10r/m、api 120r/m）、安全响应头、/docs 屏蔽全部失效；
# 叠加上 TRUST_PROXY_HEADERS=true，伪造 X-Forwarded-For 即可绕过按 IP 的
# 登录锁定与注册限流；Vite 还带 /@fs/ 读工程文件的能力。仅用于演示。
Write-Output ''
Write-Output '!! 这些地址只用于演示，不能当作正式服务地址对外发布：'
Write-Output '   - 隧道绕过 nginx，认证/接口限流与 /docs 屏蔽均不生效'
Write-Output '   - TRUST_PROXY_HEADERS=true 下可伪造 X-Forwarded-For 绕过 IP 锁定'
Write-Output '   - 5173 是 Vite 开发服务器（含 /@fs/ 读本地文件能力）'
Write-Output '   演示结束务必执行：.\start_tunnels.ps1 -Stop'

# ---------- 6. 自检 ----------
$py = Join-Path $Repo 'iacp\backend\venv\Scripts\python.exe'
if ((Test-Path -LiteralPath $py) -and (Test-Path -LiteralPath (Join-Path $Here 'verify_public_urls.py'))) {
    & $py (Join-Path $Here 'verify_public_urls.py')
}
