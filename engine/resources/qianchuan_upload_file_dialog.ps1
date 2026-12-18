$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)

Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;

public static class UploadWindow {
    private delegate bool EnumProc(IntPtr window, IntPtr parameter);
    [DllImport("user32.dll")] private static extern bool EnumWindows(EnumProc callback, IntPtr parameter);
    [DllImport("user32.dll")] private static extern bool EnumChildWindows(IntPtr parent, EnumProc callback, IntPtr parameter);
    [DllImport("user32.dll")] private static extern int GetDlgCtrlID(IntPtr window);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] private static extern IntPtr GetWindow(IntPtr window, uint command);
    [DllImport("user32.dll")] public static extern bool IsWindow(IntPtr window);
    [DllImport("user32.dll")] private static extern bool IsWindowVisible(IntPtr window);
    [DllImport("user32.dll")] private static extern bool IsWindowEnabled(IntPtr window);
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr window, out uint processId);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern int GetClassName(IntPtr window, StringBuilder name, int size);
    [DllImport("user32.dll", EntryPoint = "SendMessageTimeoutW", CharSet = CharSet.Unicode)]
    private static extern IntPtr SetText(IntPtr window, uint message, IntPtr size, string text, uint flags, uint timeout, out UIntPtr result);
    [DllImport("user32.dll", EntryPoint = "SendMessageTimeoutW", CharSet = CharSet.Unicode)]
    private static extern IntPtr GetText(IntPtr window, uint message, IntPtr size, StringBuilder text, uint flags, uint timeout, out UIntPtr result);
    [DllImport("user32.dll", EntryPoint = "PostMessageW")]
    private static extern bool PostMessage(IntPtr window, uint message, IntPtr wParam, IntPtr lParam);

    private static bool HasVisibleClass(IntPtr window, string expectedClass) {
        if (!IsWindowVisible(window)) return false;
        var name = new StringBuilder(256);
        GetClassName(window, name, name.Capacity);
        return name.ToString() == expectedClass;
    }

    public static uint ProcessId(IntPtr window) {
        uint processId;
        GetWindowThreadProcessId(window, out processId);
        return processId;
    }

    public static bool IsBrowserWindow(IntPtr window, uint processId) {
        return ProcessId(window) == processId && HasVisibleClass(window, "Chrome_WidgetWin_1");
    }

    public static IntPtr UniqueBrowserWindow(uint processId) {
        var windows = new List<IntPtr>();
        EnumWindows((window, parameter) => {
            if (IsBrowserWindow(window, processId)) windows.Add(window);
            return true;
        }, IntPtr.Zero);
        return windows.Count == 1 ? windows[0] : IntPtr.Zero;
    }

    public static IntPtr[] OwnedDialogs(IntPtr owner) {
        var windows = new List<IntPtr>();
        EnumWindows((window, parameter) => {
            if (GetWindow(window, 4) == owner && HasVisibleClass(window, "#32770")) windows.Add(window);
            return true;
        }, IntPtr.Zero);
        return windows.ToArray();
    }

    public static IntPtr UniqueControl(IntPtr dialog, int id, string windowClass) {
        var matches = new List<IntPtr>();
        EnumChildWindows(dialog, (window, parameter) => {
            if (GetDlgCtrlID(window) == id && IsWindowEnabled(window) && HasVisibleClass(window, windowClass)) matches.Add(window);
            return true;
        }, IntPtr.Zero);
        return matches.Count == 1 ? matches[0] : IntPtr.Zero;
    }

    public static bool WriteFilename(IntPtr edit, string text) {
        const uint WM_SETTEXT = 0x000C;
        const uint SMTO_ABORTIFHUNG = 2;
        UIntPtr result;
        return SetText(edit, WM_SETTEXT, IntPtr.Zero, text, SMTO_ABORTIFHUNG, 2000, out result) != IntPtr.Zero && result != UIntPtr.Zero;
    }

    public static bool FilenameMatches(IntPtr edit, string expected) {
        const uint WM_GETTEXT = 0x000D;
        const uint SMTO_ABORTIFHUNG = 2;
        var actual = new StringBuilder(expected.Length + 2);
        UIntPtr result;
        return GetText(edit, WM_GETTEXT, new IntPtr(actual.Capacity), actual, SMTO_ABORTIFHUNG, 2000, out result) != IntPtr.Zero &&
            actual.ToString() == expected;
    }

    public static bool ClickOpen(IntPtr button) {
        const uint BM_CLICK = 0x00F5;
        return PostMessage(button, BM_CLICK, IntPtr.Zero, IntPtr.Zero);
    }
}
'@

function Reply([string] $Value) {
    [Console]::WriteLine($Value)
    [Console]::Out.Flush()
}

try {
    $request = [Console]::ReadLine() | ConvertFrom-Json
    $paths = @($request.paths)
    if ($paths.Count -eq 0) { Reply 'BAD_PATHS'; exit 1 }
    foreach ($filePath in $paths) {
        if (![IO.Path]::IsPathRooted($filePath) -or $filePath.Contains('"') -or
            [IO.Path]::GetExtension($filePath) -ine '.mp4' -or ![IO.File]::Exists($filePath)) {
            Reply 'BAD_PATHS'
            exit 1
        }
    }
    $browserId = [uint32] $request.browserId
    $owner = [UploadWindow]::UniqueBrowserWindow($browserId)
    if ($owner -eq [IntPtr]::Zero) { Reply 'NO_BROWSER'; exit 1 }
    if ([UploadWindow]::OwnedDialogs($owner).Length -ne 0) {
        Reply 'BUSY'
        exit 1
    }
    $chromePath = (Get-Process -Id $browserId).Path
    if (!$chromePath) { Reply 'NO_CHROME_PATH'; exit 1 }
    Reply 'READY'

    $timer = [Diagnostics.Stopwatch]::StartNew()
    $dialog = [IntPtr]::Zero
    while ($timer.ElapsedMilliseconds -lt 8000) {
        $dialogs = [UploadWindow]::OwnedDialogs($owner)
        if ($dialogs.Length -gt 1) { Reply 'MULTI_DIALOG'; exit 1 }
        if ($dialogs.Length -eq 1 -and [UploadWindow]::GetForegroundWindow() -eq $dialogs[0]) {
            $dialog = $dialogs[0]
            break
        }
        Start-Sleep -Milliseconds 100
    }
    if ($dialog -eq [IntPtr]::Zero) { Reply 'NO_DIALOG'; exit 1 }
    if ((Get-Process -Id ([UploadWindow]::ProcessId($dialog))).Path -ine $chromePath) {
        Reply 'DIALOG_MISMATCH'
        exit 1
    }

    # The common dialog uses ID 1148 for the filename edit and ID 1 for Open.
    $inputValue = if ($paths.Count -eq 1) { $paths[0] } else {
        ($paths | ForEach-Object { '"' + $_ + '"' }) -join ' '
    }
    $timer.Restart()
    $filled = $false
    while ($timer.ElapsedMilliseconds -lt 3000) {
        if ([UploadWindow]::GetForegroundWindow() -ne $dialog) { Reply 'FOREGROUND_LOST'; exit 1 }
        $filename = [UploadWindow]::UniqueControl($dialog, 1148, 'Edit')
        $open = [UploadWindow]::UniqueControl($dialog, 1, 'Button')
        if ($filename -ne [IntPtr]::Zero -and $open -ne [IntPtr]::Zero -and
            [UploadWindow]::WriteFilename($filename, $inputValue) -and
            [UploadWindow]::FilenameMatches($filename, $inputValue)) {
            $filled = $true
            break
        }
        Start-Sleep -Milliseconds 100
    }
    if (!$filled) { Reply 'PATH_NOT_WRITTEN'; exit 1 }
    Reply 'FILLED'

    if ([Console]::ReadLine() -cne 'OPEN') { Reply 'BAD_OPEN_CMD'; exit 1 }
    $dialogs = [UploadWindow]::OwnedDialogs($owner)
    if ($dialogs.Length -ne 1 -or $dialogs[0] -ne $dialog -or
        [UploadWindow]::GetForegroundWindow() -ne $dialog -or
        [UploadWindow]::UniqueControl($dialog, 1148, 'Edit') -ne $filename -or
        [UploadWindow]::UniqueControl($dialog, 1, 'Button') -ne $open -or
        ![UploadWindow]::FilenameMatches($filename, $inputValue) -or
        ![UploadWindow]::ClickOpen($open)) {
        Reply 'OPEN_VERIFY_FAILED'
        exit 1
    }
    $timer.Restart()
    while ([UploadWindow]::IsWindow($dialog) -and $timer.ElapsedMilliseconds -lt 7000) {
        Start-Sleep -Milliseconds 100
    }
    if ([UploadWindow]::IsWindow($dialog)) { Reply 'DIALOG_REMAINED'; exit 1 }
    Reply 'OPENED'
} catch {
    Reply 'ERROR'
    exit 1
}
