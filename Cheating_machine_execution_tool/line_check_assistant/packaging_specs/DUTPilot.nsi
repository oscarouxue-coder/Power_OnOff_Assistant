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

; WriteUninstaller copies the PE resources. Both stubs read the same stored
; ZIP member from their own image, never an EXE from the installation path.
; Keep the verified file open without write/delete sharing until ExecWait ends.
!macro ExtractManager
  System::Call 'kernel32::FindResourceW(p 0, p 102, w "DUTPILOT") p.r1'
  StrCmp $1 0 failed
  System::Call 'kernel32::SizeofResource(p 0, p r1) i.r2'
  StrCmp $2 "${ARCHIVE_SIZE}" 0 failed
  System::Call 'kernel32::LoadResource(p 0, p r1) p.r2'
  StrCmp $2 0 failed
  System::Call 'kernel32::LockResource(p r2) p.r3'
  StrCmp $3 0 failed
  IntPtrOp $3 $3 + ${MANAGER_OFFSET}
  StrCpy $1 "$PLUGINSDIR\Manager.exe"
  System::Call 'kernel32::CreateFileW(w r1, i 0x40000000, i 0, p 0, i 1, i 128, p 0) p.r4'
  StrCmp $4 -1 failed
  System::Call 'kernel32::WriteFile(p r4, p r3, i ${MANAGER_SIZE}, *i .r5, p 0) i.r6'
  System::Call 'kernel32::CloseHandle(p r4)'
  StrCmp $6 0 failed
  StrCmp $5 "${MANAGER_SIZE}" 0 failed

  System::Call 'kernel32::CreateFileW(w r1, i 0x80000000, i 1, p 0, i 3, i 128, p 0) p.r9'
  StrCmp $9 -1 failed
  System::Call 'kernel32::GetFileSizeEx(p r9, *l .r1) i.r2'
  StrCmp $2 0 invalid_manager
  StrCmp $1 "${MANAGER_SIZE}" 0 invalid_manager
  System::Call 'kernel32::CreateFileMappingW(p r9, p 0, i 2, i 0, i 0, p 0) p.r3'
  StrCmp $3 0 invalid_manager
  System::Call 'kernel32::MapViewOfFile(p r3, i 4, i 0, i 0, p 0) p.r4'
  System::Call 'kernel32::CloseHandle(p r3)'
  StrCmp $4 0 invalid_manager
  System::Alloc 32
  Pop $5
  ${If} $5 == 0
    System::Call 'kernel32::UnmapViewOfFile(p r4)'
    Goto invalid_manager
  ${EndIf}
  System::Call 'crypt32::CryptHashCertificate2(w "SHA256", i 0, p 0, p r4, i ${MANAGER_SIZE}, p r5, *i 32) i.r6'
  System::Call 'kernel32::UnmapViewOfFile(p r4)'
  System::Call 'crypt32::CryptBinaryToStringW(p r5, i 32, i 0x4000000C, w .r7, *i 65) i.r8'
  System::Free $5
  StrCmp $6 0 invalid_manager
  StrCmp $8 0 invalid_manager
  StrCmp $7 "${MANAGER_SHA256}" verified_manager
invalid_manager:
  System::Call 'kernel32::CloseHandle(p r9)'
  Goto failed
verified_manager:
  ClearErrors
!macroend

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
  !insertmacro ExtractManager
  ExecWait '"$PLUGINSDIR\Manager.exe" --dutpilot-install "$INSTDIR" "$SMPROGRAMS" "$DESKTOP" "$EXEPATH" "$0" "${RELEASE}"' $2
  IfErrors invalid_manager
  System::Call 'kernel32::CloseHandle(p r9)'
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
  IfErrors failed
  !insertmacro ExtractManager
  ExecWait '"$PLUGINSDIR\Manager.exe" --dutpilot-uninstall "$INSTDIR" "$SMPROGRAMS" "$DESKTOP"' $2
  IfErrors invalid_manager
  System::Call 'kernel32::CloseHandle(p r9)'
  StrCmp $2 0 done
failed:
  SetErrorLevel 1
  Abort "卸载未完成，请检查提示并重试。"
done:
SectionEnd
