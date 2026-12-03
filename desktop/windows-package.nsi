Unicode true
RequestExecutionLevel user
Name "EnGenie ${APP_VERSION}"
OutFile "${OUTPUT}"
InstallDir "$LOCALAPPDATA\Programs\EnGenie Desktop"
InstallDirRegKey HKCU "Software\EnGenie\Desktop" "Directory"
Icon "${APP_ICON}"
SetCompressor /SOLID lzma
CRCCheck force
AllowSkipFiles off
VIProductVersion "${APP_VERSION}.0"
VIAddVersionKey "ProductName" "EnGenie"
VIAddVersionKey "FileDescription" "EnGenie Desktop Setup"
VIAddVersionKey "FileVersion" "${APP_VERSION}"
VIAddVersionKey "LegalCopyright" "EnGenie"

!include MUI2.nsh
!include LogicLib.nsh
!define MUI_ICON "${APP_ICON}"
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_RUN "$INSTDIR\app\EnGenie.exe"
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_LANGUAGE "English"
!insertmacro MUI_LANGUAGE "SimpChinese"

LangString folderBusy ${LANG_ENGLISH} "Close EnGenie and any open setup window, then try again."
LangString folderBusy ${LANG_SIMPCHINESE} "请先退出 EnGenie，关闭其他安装窗口，再重试。"
LangString folderOccupied ${LANG_ENGLISH} "This folder contains another application. Choose a different folder for EnGenie."
LangString folderOccupied ${LANG_SIMPCHINESE} "此目录已包含其他应用，请为 EnGenie 选择另一个目录。"
LangString writeFailed ${LANG_ENGLISH} "Could not install EnGenie in this folder. Check free space and write access, then try again."
LangString writeFailed ${LANG_SIMPCHINESE} "无法将 EnGenie 安装到这个目录。请检查剩余空间和写入权限，然后重试。"

LangString noRuntime ${LANG_ENGLISH} "Install the Microsoft Edge WebView2 Runtime and .NET Framework 4.8 or later from your company software center, then run setup again."
LangString noRuntime ${LANG_SIMPCHINESE} "请先通过公司软件中心安装 Microsoft Edge WebView2 Runtime 和 .NET Framework 4.8 或更高版本，再运行安装程序。"

Var staging
Function .onInit
  System::Call 'kernel32::CreateMutexW(p0, i0, w "Local\EnGenieDesktopSetup") p.r0 ?e'
  Pop $1
  ${If} $1 == 183
    MessageBox MB_ICONEXCLAMATION|MB_OK "$(folderBusy)" /SD IDOK
    Abort
  ${EndIf}
FunctionEnd

Section
  ; Publish the whole runtime together. Keep the previous copy recoverable across an interrupted upgrade.
  ClearErrors
  SetOutPath "$INSTDIR"
  ${If} ${FileExists} "$INSTDIR\app.previous\*.*"
    ${IfNot} ${FileExists} "$INSTDIR\app.previous\.engenie-desktop"
      Goto occupied
    ${EndIf}
    ${If} ${FileExists} "$INSTDIR\app\.engenie-desktop"
      RMDir /r "$INSTDIR\app.previous"
    ${Else}
      Rename "$INSTDIR\app.previous" "$INSTDIR\app"
    ${EndIf}
    IfErrors busy
  ${EndIf}
  ${If} ${FileExists} "$INSTDIR\app\*.*"
    ${IfNot} ${FileExists} "$INSTDIR\app\.engenie-desktop"
      Goto occupied
    ${EndIf}
    FileOpen $0 "$INSTDIR\app\EnGenie.exe" a
    IfErrors busy
    FileClose $0
  ${EndIf}
  ClearErrors
  GetTempFileName $staging "$INSTDIR"
  IfErrors failed
  Delete "$staging"
  SetOutPath "$staging"
  IfErrors failed
  File /r "${PAYLOAD}/*"
  IfErrors failed
  nsExec::Exec '"$staging\EnGenie.exe" --check-runtime'
  Pop $0
  ${If} $0 != "0"
    MessageBox MB_ICONEXCLAMATION|MB_OK "$(noRuntime)" /SD IDOK
    SetErrorLevel 2
    Abort
  ${EndIf}
  FileOpen $0 "$staging\.engenie-desktop" w
  IfErrors failed
  FileWrite $0 "${APP_VERSION}"
  FileClose $0
  IfErrors failed
  SetOutPath "$INSTDIR"
  ${If} ${FileExists} "$INSTDIR\app\.engenie-desktop"
    Rename "$INSTDIR\app" "$INSTDIR\app.previous"
    IfErrors busy
  ${EndIf}
  Rename "$staging" "$INSTDIR\app"
  ${If} ${Errors}
    ${If} ${FileExists} "$INSTDIR\app.previous\.engenie-desktop"
      Rename "$INSTDIR\app.previous" "$INSTDIR\app"
    ${EndIf}
    Goto failed
  ${EndIf}
  StrCpy $staging ""
  ${If} ${FileExists} "$INSTDIR\app.previous\.engenie-desktop"
    RMDir /r "$INSTDIR\app.previous"
  ${EndIf}
  WriteRegStr HKCU "Software\EnGenie\Desktop" "Directory" "$INSTDIR"
  CreateShortcut "$SMPROGRAMS\EnGenie Desktop.lnk" "$INSTDIR\app\EnGenie.exe"
  Goto done
  occupied:
    MessageBox MB_ICONEXCLAMATION|MB_OK "$(folderOccupied)" /SD IDOK
    Abort
  busy:
    MessageBox MB_ICONEXCLAMATION|MB_OK "$(folderBusy)" /SD IDOK
    Abort
  failed:
    MessageBox MB_ICONSTOP|MB_OK "$(writeFailed)" /SD IDOK
    Abort
  done:
SectionEnd

Function .onGUIEnd
  ${If} $staging != ""
    SetOutPath "$INSTDIR"
    RMDir /r "$staging"
  ${EndIf}
FunctionEnd
