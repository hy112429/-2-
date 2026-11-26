#requires -Version 5.1
<#
投广管理客户端 · 冒烟门禁
============================================================
用途：改完代码后一条命令验证"没有引入运行错误"，并给 pre-push 钩子做闸门。
返回码：0 = 全部通过；1 = 有失败项。

用法（在仓库根目录）：
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\smoke.ps1
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\smoke.ps1 -Full
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\smoke.ps1 -LogMinutes 480
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\smoke.ps1 -SkipNode

参数：
  -Full          追加 Python 全量测试（含浏览器/视频相关，慢，可能数分钟）
  -LogMinutes n  额外扫描客户端诊断日志最近 n 分钟（0 = 关闭，默认 120）
  -SkipNode      跳过桌面端 Node 测试
#>
param(
    [switch]$Full,
    [int]$LogMinutes = 120,
    [switch]$SkipNode
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$results = New-Object System.Collections.ArrayList

# 快速回归模块：只包含不依赖浏览器、不依赖真实平台、当前全部通过的引擎测试。
# 新增功能时把自己的测试模块加进这里；浏览器/视频类测试放到 -Full 分支。
$fastModules = @(
    'test_db',
    'test_qianchuan_plan',
    'test_qianchuan_material_status',
    'test_qianchuan_violations',
    'test_publish_queue',
    'test_publish_queue_manual_retry',
    'test_publish_scheduler',
    'test_post_publish_material',
    'test_asset_library_step17',
    'test_baiying_cart_download_state',
    'test_moving_watermark_quality',
    'test_video_visual_dedupe',
    'test_selection_candidate_pool_reuse'
)

function Add-Result {
    param([string]$Name, [string]$Status, [int]$Seconds, [string]$Detail = '')
    [void]$results.Add([pscustomobject]@{
            Check   = $Name
            Status  = $Status
            Seconds = $Seconds
            Detail  = $Detail
        })
    $color = switch ($Status) { 'PASS' { 'Green' } 'FAIL' { 'Red' } 'WARN' { 'Yellow' } default { 'Gray' } }
    Write-Host ("[{0}] {1}  ({2}s) {3}" -f $Status, $Name, $Seconds, $Detail) -ForegroundColor $color
}

function Invoke-Check {
    param([string]$Name, [scriptblock]$Action)

    $sw = [Diagnostics.Stopwatch]::StartNew()
    # 子进程把进度写到 stderr 时，Stop 模式会把它当成终止错误；这里临时放行。
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = & $Action 2>&1
        $code = $LASTEXITCODE
        $sw.Stop()
        $text = ($output | Out-String).Trim()
        if ($code -eq 0) {
            Add-Result -Name $Name -Status 'PASS' -Seconds ([int]$sw.Elapsed.TotalSeconds)
        }
        else {
            $lines = @($text -split "`r?`n" | Where-Object { $_.Trim() -ne '' })
            $key = @($lines | Where-Object { $_ -match '✖|FAILED|AssertionError|Traceback|Error:' } | Select-Object -Last 4)
            if ($key.Count -eq 0) { $key = @($lines | Select-Object -Last 4) }
            $tail = ($key -join ' | ')
            if ($tail.Length -gt 400) { $tail = $tail.Substring(0, 400) + '...' }
            Add-Result -Name $Name -Status 'FAIL' -Seconds ([int]$sw.Elapsed.TotalSeconds) -Detail $tail
        }
    }
    catch {
        $sw.Stop()
        Add-Result -Name $Name -Status 'FAIL' -Seconds ([int]$sw.Elapsed.TotalSeconds) -Detail $_.Exception.Message
    }
    finally {
        $ErrorActionPreference = $previous
    }
}

# ---------- 环境探测 ----------
$python = Join-Path $root 'engine\.venv\Scripts\python.exe'
if (-not (Test-Path $python)) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { $python = $cmd.Source } else { $python = $null }
}

$node = $null
$nodeCmd = Get-Command node -ErrorAction SilentlyContinue
if ($nodeCmd) {
    $node = $nodeCmd.Source
}
else {
    $runtimeRoot = Join-Path $env:USERPROFILE '.cache\codex-runtimes'
    if (Test-Path $runtimeRoot) {
        $candidate = Get-ChildItem $runtimeRoot -Filter 'node.exe' -Recurse -Depth 4 -ErrorAction SilentlyContinue |
            Where-Object { $_.FullName -match 'codex-primary-runtime\\dependencies\\node\\bin' } |
            Select-Object -First 1
        if ($candidate) { $node = $candidate.FullName }
    }
}

Write-Host "仓库: $root"
Write-Host "Python: $python"
Write-Host "Node: $(if ($node) { $node } else { '未找到（将跳过 Node 测试）' })"
Write-Host ('-' * 70)

# ---------- 1. Python 语法编译 ----------
if (-not $python) {
    Add-Result -Name 'python 环境' -Status 'FAIL' -Seconds 0 -Detail '未找到 engine\.venv 或 python'
}
else {
    Invoke-Check 'Python 语法编译 (engine)' {
        & $python -m compileall -q -x '(\.venv|__pycache__)' (Join-Path $root 'engine')
    }

    # ---------- 2. Python 快速回归测试 ----------
    Invoke-Check "Python 快速回归 ($($fastModules.Count) 个模块)" {
        Push-Location (Join-Path $root 'engine')
        try {
            & $python -m unittest @fastModules
        }
        finally {
            Pop-Location
        }
    }

    if ($Full) {
        Invoke-Check 'Python 全量测试 (含浏览器/视频，慢)' {
            Push-Location (Join-Path $root 'engine')
            try {
                & $python -m unittest discover -s . -p 'test_*.py' -t .
            }
            finally {
                Pop-Location
            }
        }
    }
}

# ---------- 3. 桌面端 Node 测试 ----------
if (-not $SkipNode) {
    if (-not $node) {
        Add-Result -Name '桌面端 Node 测试' -Status 'WARN' -Seconds 0 -Detail '未找到 node，已跳过'
    }
    else {
        $testFiles = @(Get-ChildItem (Join-Path $root 'desktop\scripts') -Filter '*.test.mjs' -ErrorAction SilentlyContinue |
                ForEach-Object { $_.FullName })
        if ($testFiles.Count -eq 0) {
            Add-Result -Name '桌面端 Node 测试' -Status 'WARN' -Seconds 0 -Detail '未找到 *.test.mjs'
        }
        else {
            Invoke-Check "桌面端 Node 测试 ($($testFiles.Count) 个文件)" {
                & $node --test @testFiles
            }
        }
    }
}

# ---------- 4. 诊断日志扫描（只提示，不阻断） ----------
if ($LogMinutes -gt 0) {
    $logRoot = Join-Path $env:APPDATA 'touguang-client-client-data-v1\client-data\data\diagnostics'
    if (-not (Test-Path $logRoot)) {
        Add-Result -Name "诊断日志扫描" -Status 'WARN' -Seconds 0 -Detail '未找到 diagnostics 目录'
    }
    else {
        $since = (Get-Date).AddMinutes(-$LogMinutes)
        $files = @(Get-ChildItem $logRoot -Filter '*.jsonl' -Recurse -ErrorAction SilentlyContinue |
                Where-Object { $_.LastWriteTime -ge $since })
        if ($files.Count -eq 0) {
            Add-Result -Name "诊断日志扫描 (近 $LogMinutes 分钟)" -Status 'PASS' -Seconds 0 -Detail '无新日志'
        }
        else {
            $hits = @(Select-String -Path $files.FullName -Pattern 'Traceback \(most recent call last\)|"level"\s*:\s*"error"|未处理异常' -ErrorAction SilentlyContinue)
            if ($hits.Count -eq 0) {
                Add-Result -Name "诊断日志扫描 (近 $LogMinutes 分钟)" -Status 'PASS' -Seconds 0 -Detail "$($files.Count) 个文件无异常"
            }
            else {
                $first = $hits[0]
                Add-Result -Name "诊断日志扫描 (近 $LogMinutes 分钟)" -Status 'WARN' -Seconds 0 `
                    -Detail "$($hits.Count) 条异常，首条: $($first.Filename):$($first.LineNumber)"
            }
        }
    }
}

# ---------- 汇总 ----------
Write-Host ('-' * 70)
$failed = @($results | Where-Object { $_.Status -eq 'FAIL' })
$results | Format-Table -AutoSize | Out-String | Write-Host
Write-Host ("通过 {0} / 失败 {1} / 警告 {2}" -f `
    @($results | Where-Object { $_.Status -eq 'PASS' }).Count, $failed.Count, `
    @($results | Where-Object { $_.Status -eq 'WARN' }).Count)

if ($failed.Count -gt 0) {
    Write-Host '门禁失败：先修复上面 FAIL 项再提交或推送。' -ForegroundColor Red
    exit 1
}

Write-Host '冒烟通过。' -ForegroundColor Green
exit 0
