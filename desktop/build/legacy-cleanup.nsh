!ifndef BUILD_UNINSTALLER
!include nsDialogs.nsh

Var TgLegacyPortable
Var TgLegacyPortableField
Var TgPreviousUserInstall
Var TgPreviousMachineInstall

!macro customInit
  ReadRegStr $TgPreviousUserInstall HKCU "${INSTALL_REGISTRY_KEY}" InstallLocation
  ReadRegStr $TgPreviousMachineInstall HKLM "${INSTALL_REGISTRY_KEY}" InstallLocation
  ${If} ${Silent}
    ${If} $TgPreviousUserInstall != ""
    ${OrIf} $TgPreviousMachineInstall != ""
      SetErrorLevel 2
      Abort
    ${EndIf}
  ${EndIf}
!macroend

!macro customPageAfterChangeDir
  Page custom TgLegacyCreate TgLegacyLeave
  Function TgNormalizeInstallDir
    !ifdef allowToChangeInstallationDirectory
      ${StrContains} $0 "${APP_FILENAME}" $INSTDIR
      ${If} $0 == ""
        StrCpy $INSTDIR "$INSTDIR\${APP_FILENAME}"
      ${EndIf}
    !endif
  FunctionEnd
!macroend

Function TgLegacyCreate
  Call TgNormalizeInstallDir
  nsDialogs::Create 1018
  Pop $0
  ${If} $0 == error
    Abort
  ${EndIf}
  ${NSD_CreateLabel} 0 0 100% 64u "升级前先备份商品、素材和账号资料。$\r$\n安装目录：$INSTDIR$\r$\n旧安装：$TgPreviousUserInstall $TgPreviousMachineInstall"
  Pop $0
  ${NSD_CreateLabel} 0 68u 100% 23u "可选：填写一个确认属于本客户端的旧便携目录。安装后将它移到原盘的隔离目录，可恢复。"
  Pop $0
  ${NSD_CreateDirRequest} 0 93u 100% 13u "$TgLegacyPortable"
  Pop $TgLegacyPortableField
  ${NSD_CreateLabel} 0 112u 100% 29u "请先关闭旧客户端及其专属浏览器。已登记的旧任务保留并停止自动续跑。"
  Pop $0
  nsDialogs::Show
FunctionEnd

Function TgLegacyLeave
  ${NSD_GetText} $TgLegacyPortableField $TgLegacyPortable
  InitPluginsDir
  File /oname=$PLUGINSDIR\legacy-cleanup.ps1 "${BUILD_RESOURCES_DIR}\legacy-cleanup.ps1"
  MessageBox MB_YESNO|MB_ICONQUESTION|MB_DEFBUTTON2 "确认备份上述旧版资料，再安装到 $INSTDIR？" IDYES TgPrepareConfirmed
  Abort
TgPrepareConfirmed:
  Delete "$PLUGINSDIR\legacy-cleanup-error.txt"
  nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "$PLUGINSDIR\legacy-cleanup.ps1" -Action Prepare -InstallDir "$INSTDIR" -OldUserDir "$TgPreviousUserInstall" -OldMachineDir "$TgPreviousMachineInstall" -PortableDir "$TgLegacyPortable" -Manifest "$PLUGINSDIR\legacy-upgrade.json" -ErrorFile "$PLUGINSDIR\legacy-cleanup-error.txt"'
  Pop $0
  Pop $1
  ${If} $0 != 0
    Call TgReadCleanupError
    ${If} $0 == 20
      MessageBox MB_RETRYCANCEL|MB_ICONEXCLAMATION "安装前需要关闭占用的程序。$\r$\n$1$\r$\n关闭后点击「重试」。" IDRETRY TgPrepareConfirmed
    ${Else}
      MessageBox MB_OK|MB_ICONSTOP "升级准备未完成，旧安装保留。$\r$\n$1"
    ${EndIf}
    Abort
  ${EndIf}
FunctionEnd

Function TgReadCleanupError
  ClearErrors
  FileOpen $2 "$PLUGINSDIR\legacy-cleanup-error.txt" r
  IfErrors TgCleanupErrorFallback
  FileReadUTF16LE $2 $1
  FileClose $2
  ${If} $1 != ""
    Return
  ${EndIf}
TgCleanupErrorFallback:
  StrCpy $1 "无法读取升级脚本的详细原因（退出状态 $0）。"
FunctionEnd

!macro customInstall
  ${If} ${FileExists} "$PLUGINSDIR\legacy-upgrade.json"
    Delete "$PLUGINSDIR\legacy-cleanup-error.txt"
    nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "$PLUGINSDIR\legacy-cleanup.ps1" -Action Finalize -InstallDir "$INSTDIR" -Manifest "$PLUGINSDIR\legacy-upgrade.json" -ErrorFile "$PLUGINSDIR\legacy-cleanup-error.txt"'
    Pop $0
    Pop $1
    ${If} $0 != 0
      Call TgReadCleanupError
      MessageBox MB_OK|MB_ICONEXCLAMATION "客户端已安装，但旧版收尾未完成。$\r$\n$1"
    ${EndIf}
  ${EndIf}
!macroend
!endif
