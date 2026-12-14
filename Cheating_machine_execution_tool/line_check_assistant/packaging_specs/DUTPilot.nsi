Unicode true
!include "MUI2.nsh"
!include "x64.nsh"
!include "Sections.nsh"
!define KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\DUTPilot"
Name "DUTPilot"
OutFile "${OUTPUT}"
RequestExecutionLevel user
InstallDir "$LOCALAPPDATA\Programs\DUTPilot"
CRCCheck force
SetCompressor /FINAL zlib
VIProductVersion "${RELEASE}.0"
VIAddVersionKey "ProductName" "DUTPilot"
VIAddVersionKey "FileDescription" "DUTPilot 安装程序"
VIAddVersionKey "FileVersion" "${RELEASE}"
VIAddVersionKey "ProductVersion" "${RELEASE}"
VIAddVersionKey "LegalCopyright" "DUTPilot"
PEAddResource "${HEADER}" "DUTPILOT" "#101"
PEAddResource "${ARCHIVE}" "DUTPILOT" "#102"

!define MUI_ICON "${ICONFILE}"
!define MUI_UNICON "${ICONFILE}"
!define MUI_ABORTWARNING
!define MUI_FINISHPAGE_RUN "$INSTDIR\DUTPilot.exe"
!define MUI_FINISHPAGE_RUN_TEXT "启动 DUTPilot"
!define MUI_COMPONENTSPAGE_NODESC
!insertmacro MUI_PAGE_WELCOME
!define MUI_PAGE_CUSTOMFUNCTION_PRE DirectoryPre
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_COMPONENTS
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "SimpChinese"

Var Existing
Function .onInit
  ${IfNot} ${RunningX64}
    MessageBox MB_ICONSTOP "DUTPilot 需要 64 位 Windows。"
    Abort
  ${EndIf}
  SetRegView 64
  SetShellVarContext current
  ReadRegStr $Existing HKCU "${KEY}" "InstallLocation"
  StrCmp $Existing "" +2
    StrCpy $INSTDIR $Existing
FunctionEnd

Function DirectoryPre
  StrCmp $Existing "" +2
    Abort
FunctionEnd

Section "DUTPilot 工作台" Main
  SectionIn RO
  ClearErrors
  InitPluginsDir
  SetOutPath "$PLUGINSDIR"
  File "/oname=Manager.exe" "${LAUNCHER}"
  WriteUninstaller "$PLUGINSDIR\Uninstall.exe"
  IfErrors failed
  StrCpy $OUTDIR "$INSTDIR"
  CreateShortcut "$PLUGINSDIR\DUTPilot.lnk" "$INSTDIR\DUTPilot.exe"
  StrCpy $OUTDIR "$PLUGINSDIR"
  IfErrors failed
  StrCpy $0 0
  SectionGetFlags 1 $1
  IntOp $0 $1 & ${SF_SELECTED}
  DetailPrint "正在核对安装目录、工作台状态和运行文件…"
  ClearErrors
  ExecWait '"$PLUGINSDIR\Manager.exe" --dutpilot-install "$INSTDIR" "$SMPROGRAMS" "$DESKTOP" "$EXEPATH" "$0" "${RELEASE}"' $2
  IfErrors failed
  StrCmp $2 0 done
failed:
  SetErrorLevel 1
  Abort "安装未完成，请检查上方提示并重试。"
done:
  SetOutPath "$INSTDIR"
SectionEnd

Section "创建桌面快捷方式" Desktop
SectionEnd

Section "Uninstall"
  SetShellVarContext current
  ClearErrors
  InitPluginsDir
  SetOutPath "$PLUGINSDIR"
  File "/oname=Manager.exe" "${LAUNCHER}"
  IfErrors failed
  ClearErrors
  ExecWait '"$PLUGINSDIR\Manager.exe" --dutpilot-uninstall "$INSTDIR" "$SMPROGRAMS" "$DESKTOP"' $2
  IfErrors failed
  StrCmp $2 0 done
failed:
  SetErrorLevel 1
  Abort "卸载未完成，请检查提示并重试。"
done:
SectionEnd
