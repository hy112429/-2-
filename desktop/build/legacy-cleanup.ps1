[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][ValidateSet('Prepare', 'Finalize')][string]$Action,
    [Parameter(Mandatory = $true)][string]$InstallDir,
    [Parameter(Mandatory = $true)][string]$Manifest,
    [AllowEmptyString()][string]$OldUserDir = '',
    [AllowEmptyString()][string]$OldMachineDir = '',
    [AllowEmptyString()][string]$PortableDir = '',
    [AllowEmptyString()][string]$ErrorFile = ''
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$failureExitCode = 1
$appDataDir = Join-Path $env:APPDATA 'touguang-client-client-data-v1'
$documents = @('client-data', 'data', 'downloads', 'browser-profiles', 'session-data', 'Partitions',
    'Local State', 'Preferences', 'app-settings.json', 'selection-schedule.json', 'Local Storage', 'Network')

function Resolve-LocalPath([string]$Value) {
    if ($Value -notmatch '^[A-Za-z]:\\') { throw "仅支持本机磁盘路径：$Value" }
    $full = [IO.Path]::GetFullPath($Value).TrimEnd('\')
    if ($full.Length -le 2) { throw '不能把磁盘根目录作为程序目录。' }
    $cursor = $full
    while ($cursor.Length -gt 3) {
        if (Test-Path -LiteralPath $cursor) {
            $entry = Get-Item -LiteralPath $cursor -Force
            if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw "路径经过重解析点，请核对后单独迁移：$cursor"
            }
        }
        $cursor = Split-Path -Parent $cursor
    }
    return $full
}

function Test-InPath([string]$Child, [string]$Parent) {
    return $Child.Equals($Parent, [StringComparison]::OrdinalIgnoreCase) -or
        $Child.StartsWith("$Parent\", [StringComparison]::OrdinalIgnoreCase)
}

function Confirm-ProgramDirectory([string]$Path) {
    $exe = Join-Path $Path 'touguang-client.exe'
    $archive = Join-Path $Path 'resources\app.asar'
    if (-not (Test-Path -LiteralPath $exe -PathType Leaf) -or -not (Test-Path -LiteralPath $archive -PathType Leaf)) {
        throw "无法识别旧客户端程序目录：$Path"
    }
    $metadata = [Diagnostics.FileVersionInfo]::GetVersionInfo($exe)
    if ($metadata.ProductName -notmatch '^(投广管理客户端|touguang-client)$') {
        throw "旧程序的产品标识不匹配：$Path"
    }
}

function Save-Tree([string]$From, [string]$To) {
    $fromFull = Resolve-LocalPath $From
    $toFull = Resolve-LocalPath $To
    if (Test-InPath $toFull $fromFull) { throw '备份目录位于原目录内，已停止。' }
    $null = New-Item -ItemType Directory -Path $toFull -Force
    & "$env:SystemRoot\System32\robocopy.exe" $fromFull $toFull /E /XJ /SL /R:1 /W:1 /COPY:DAT /DCOPY:DAT /NFL /NDL /NJH /NJS /NP | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "备份失败，请关闭占用此目录的程序并重试：$fromFull" }
}

function Reserve-BackupRoot {
    $name = 'upgrade-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + [Guid]::NewGuid().ToString('N').Substring(0, 6)
    $bases = @()
    if (Test-Path -LiteralPath 'D:\') { $bases += 'D:\software\codex\touguang-client-upgrades' }
    $bases += (Join-Path $env:LOCALAPPDATA 'touguang-client-upgrades')
    foreach ($base in $bases) {
        try {
            $candidate = Resolve-LocalPath (Join-Path $base $name)
            $null = New-Item -ItemType Directory -Path $candidate -Force
            return $candidate
        } catch [UnauthorizedAccessException] {
            continue
        }
    }
    throw '当前用户无法创建升级备份目录。'
}

function Save-UserData([string]$Source, [string]$Backup, [string]$Label) {
    if (-not (Test-Path -LiteralPath $Source -PathType Container)) { return }
    $sourceFull = Resolve-LocalPath $Source
    $selected = @($documents | Where-Object { Test-Path -LiteralPath (Join-Path $sourceFull $_) })
    if (-not $selected.Count) { return }
    $destination = Join-Path $Backup $Label
    foreach ($entry in $selected) {
        $origin = Resolve-LocalPath (Join-Path $sourceFull $entry)
        $copy = Join-Path $destination $entry
        if (Test-Path -LiteralPath $origin -PathType Container) {
            Save-Tree $origin $copy
        } else {
            $null = New-Item -ItemType Directory -Path $destination -Force
            Copy-Item -LiteralPath $origin -Destination $copy
        }
    }
    return @{ original = $sourceFull; snapshot = $destination; kind = $Label }
}

function Get-UpgradeBlocker([string[]]$Roots) {
    $running = Get-CimInstance Win32_Process -Filter "Name='touguang-client.exe' OR Name='chrome.exe' OR Name='msedge.exe'"
    foreach ($process in $running) {
        if ($process.Name -eq 'touguang-client.exe') { return '旧客户端仍在运行，请退出后重试。' }
        if (($process.CommandLine -as [string]) -match '(?i)--user-data-dir') {
            foreach ($root in $Roots) {
                if ($root -and $process.CommandLine.IndexOf($root, [StringComparison]::OrdinalIgnoreCase) -ge 0) {
                    return '客户端专属浏览器仍在运行，请关闭该窗口后重试。'
                }
            }
        }
    }
}

function Save-OldShortcuts([string[]]$OldPaths, [string]$NewPath, [string]$Backup) {
    if (-not $OldPaths.Count) { return }
    $shortcutFolder = Join-Path $Backup '旧入口'
    $shell = New-Object -ComObject WScript.Shell
    foreach ($folder in @([Environment]::GetFolderPath('DesktopDirectory'),
                         [Environment]::GetFolderPath('Programs'),
                         [Environment]::GetFolderPath('Startup'))) {
        if (-not $folder -or -not (Test-Path -LiteralPath $folder)) { continue }
        foreach ($link in (Get-ChildItem -LiteralPath $folder -File -Filter '*.lnk')) {
            $target = $shell.CreateShortcut($link.FullName).TargetPath
            if ($target -eq (Join-Path $NewPath 'touguang-client.exe')) { continue }
            if ($OldPaths | Where-Object { $target -eq (Join-Path $_ 'touguang-client.exe') }) {
                $null = New-Item -ItemType Directory -Path $shortcutFolder -Force
                Move-Item -LiteralPath $link.FullName -Destination (Join-Path $shortcutFolder ([Guid]::NewGuid().ToString('N') + '-' + $link.Name))
            }
        }
    }
    $run = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
    if (Test-Path -LiteralPath $run) {
        $backupValues = @()
        foreach ($field in (Get-ItemProperty -LiteralPath $run).PSObject.Properties) {
            if ($field.Value -isnot [string]) { continue }
            $entry = [regex]::Match($field.Value, '^\s*(?:"([^"]+\.exe)"|(.+?\.exe))(?=\s|$)', 'IgnoreCase')
            if (-not $entry.Success) { continue }
            $target = $entry.Groups[1].Value + $entry.Groups[2].Value
            if ($target -eq (Join-Path $NewPath 'touguang-client.exe')) { continue }
            if ($OldPaths | Where-Object { $target -eq (Join-Path $_ 'touguang-client.exe') }) {
                $backupValues += @{ name = $field.Name; command = $field.Value }
            }
        }
        if ($backupValues.Count) {
            ConvertTo-Json -InputObject $backupValues | Set-Content -LiteralPath (Join-Path $Backup 'legacy-autorun.json') -Encoding UTF8
            foreach ($entry in $backupValues) {
                Remove-ItemProperty -LiteralPath $run -Name $entry.name
            }
        }
    }
}

try {
    $newPath = Resolve-LocalPath $InstallDir
    if ($Action -eq 'Prepare') {
        $oldPaths = @(@($OldUserDir, $OldMachineDir) | Where-Object { $_ -and (Test-Path -LiteralPath $_) } |
            ForEach-Object { Resolve-LocalPath $_ } | Select-Object -Unique |
            Where-Object {
                # 登记仍在但程序已被手动删除时，不做旧程序验证和备份。
                # 非空目录（含隐藏文件）、非目录路径和显式便携目录仍按原规则核验。
                -not (Test-Path -LiteralPath $_ -PathType Container) -or
                $null -ne (Get-ChildItem -LiteralPath $_ -Force | Select-Object -First 1)
            })
        if ((Test-Path -LiteralPath (Join-Path $newPath 'touguang-client.exe')) -and $oldPaths -notcontains $newPath) {
            throw '新安装目录内已有未登记的客户端。请选择新目录，并在便携目录一栏登记旧目录。'
        }
        $portable = if ($PortableDir.Trim()) { Resolve-LocalPath ($PortableDir.Trim()) } else { '' }
        foreach ($path in $oldPaths + @($portable | Where-Object { $_ })) {
            if ((Test-InPath $newPath $path) -or (Test-InPath $path $newPath)) {
                if ($path -ne $newPath -or $path -eq $portable) { throw "旧目录与新安装目录重叠：$path" }
            }
            Confirm-ProgramDirectory $path
        }
        if ($portable -and $oldPaths -contains $portable) { throw '该目录已登记为安装版，请清空便携目录输入。' }
        $legacyUserData = Join-Path $env:APPDATA 'touguang-client'
        $legacyDriveData = 'D:\software\投广客户端'
        $protectedRoots = @($appDataDir, $legacyUserData, $legacyDriveData)
        foreach ($path in $oldPaths + @($portable | Where-Object { $_ })) {
            foreach ($root in $protectedRoots) {
                if ((Test-InPath $root $path) -or (Test-InPath $path $root)) { throw "旧程序与业务数据目录重叠：$path" }
            }
        }
        $blocker = Get-UpgradeBlocker ($protectedRoots + $oldPaths + @($portable))
        if ($blocker) {
            $failureExitCode = 20
            throw $blocker
        }
        $backup = Reserve-BackupRoot
        $sources = @()
        $sources += @(Save-UserData $appDataDir $backup 'current-userdata')
        $sources += @(Save-UserData $legacyUserData $backup 'legacy-userdata')
        $sources += @(Save-UserData $legacyDriveData $backup 'legacy-drive')
        $number = 0
        foreach ($path in $oldPaths + @($portable | Where-Object { $_ })) {
            $number++
            $copy = Join-Path $backup "old-program-$number"
            Save-Tree $path $copy
            $sources += @{ original = $path; snapshot = $copy; kind = 'old-program' }
        }
        @{ installDir = $newPath; backup = $backup; oldPaths = $oldPaths; portable = $portable; sources = $sources } |
            ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $Manifest -Encoding UTF8
        Write-Output "备份完成：$backup"
    } else {
        $plan = Get-Content -LiteralPath $Manifest -Encoding UTF8 -Raw | ConvertFrom-Json
        if ($plan.installDir -ne $newPath) { throw '安装目录已变化，旧版保留。' }
        Confirm-ProgramDirectory $newPath
        $null = New-Item -ItemType Directory -Path $appDataDir -Force
        $marker = Join-Path $appDataDir 'pending-legacy-upgrade.json'
        Copy-Item -LiteralPath $Manifest -Destination $marker -Force
        if ($plan.portable) {
            $portable = Resolve-LocalPath $plan.portable
            if ((Test-InPath $portable $newPath) -or (Test-InPath $newPath $portable)) { throw '便携目录与新安装目录重叠。' }
            Confirm-ProgramDirectory $portable
            $retired = $portable + '.已隔离-' + (Get-Date -Format 'yyyyMMdd-HHmmss')
            $parent = Split-Path -Parent $portable
            if (-not (Test-InPath (Resolve-LocalPath $retired) $parent)) { throw '隔离路径不在原目录同一级。' }
            if (Test-Path -LiteralPath $retired) { throw "隔离路径已存在：$retired" }
            Move-Item -LiteralPath $portable -Destination $retired
            Set-Content -LiteralPath (Join-Path $plan.backup 'retired-portable.txt') -Value $retired -Encoding UTF8
        }
        Save-OldShortcuts (@($plan.oldPaths) + @($plan.portable | Where-Object { $_ })) $newPath $plan.backup
        Write-Output "升级备份：$($plan.backup)"
    }
} catch {
    $failureMessage = $_.Exception.Message
    if ($ErrorFile) {
        try {
            # NSIS 按 UTF-16LE 读取临时文件，避免 nsExec 捕获 UTF-8 时依赖系统代码页。
            [IO.File]::WriteAllText($ErrorFile, $failureMessage, [Text.UnicodeEncoding]::new($false, $false))
        } catch {
            Write-Output $_.Exception.Message
        }
    }
    Write-Output $failureMessage
    exit $failureExitCode
}
