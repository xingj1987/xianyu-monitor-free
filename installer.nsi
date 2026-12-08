; 闲鱼监控免费版 NSIS 安装脚本
Unicode True
RequestExecutionLevel user
SetCompressor /SOLID lzma

!define APPNAME "闲鱼监控免费版"
!define APPDIR "XianyuMonitorFree"
!define VERSION "1.0.0"

Name "${APPNAME}"
OutFile "XianyuMonitorFree-Setup.exe"
InstallDir "$LOCALAPPDATA\${APPDIR}"
InstallDirRegKey HKCU "Software\${APPDIR}" "InstallDir"
BrandingText "闲鱼监控免费版 ${VERSION}"

VIProductVersion "1.0.0.0"
VIAddVersionKey "ProductName" "闲鱼监控免费版"
VIAddVersionKey "FileDescription" "闲鱼监控免费版安装程序"
VIAddVersionKey "FileVersion" "${VERSION}"

Page directory
Page instfiles

Section "安装" SecMain
  SetOutPath "$INSTDIR"
  ; 升级时保留 data（数据库/登录态/设置）：只覆盖程序文件，不动 data
  File /r "stage\app"
  File /r "stage\web"
  File /r "stage\chrome-extension"
  File /r "stage\samples"
  File /r "stage\python"
  File "stage\start.bat"
  File "stage\README.txt"

  WriteUninstaller "$INSTDIR\uninstall.exe"
  WriteRegStr HKCU "Software\${APPDIR}" "InstallDir" "$INSTDIR"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APPDIR}" "DisplayName" "${APPNAME}"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APPDIR}" "UninstallString" '"$INSTDIR\uninstall.exe"'
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APPDIR}" "DisplayVersion" "${VERSION}"
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APPDIR}" "NoModify" 1
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APPDIR}" "NoRepair" 1

  CreateShortcut "$DESKTOP\闲鱼监控免费版.lnk" "$INSTDIR\start.bat" "" "" "" "" "" "闲鱼监控免费版"
  CreateDirectory "$SMPROGRAMS\闲鱼监控免费版"
  CreateShortcut "$SMPROGRAMS\闲鱼监控免费版\闲鱼监控免费版.lnk" "$INSTDIR\start.bat"
  CreateShortcut "$SMPROGRAMS\闲鱼监控免费版\卸载.lnk" "$INSTDIR\uninstall.exe"

  DetailPrint "安装完成。首次启动将生成随机管理员密码并显示在窗口中。"
  Exec '"$INSTDIR\start.bat"'
SectionEnd

Section "Uninstall"
  RMDir /r "$INSTDIR\app"
  RMDir /r "$INSTDIR\web"
  RMDir /r "$INSTDIR\chrome-extension"
  RMDir /r "$INSTDIR\samples"
  RMDir /r "$INSTDIR\python"
  Delete "$INSTDIR\start.bat"
  Delete "$INSTDIR\README.txt"
  Delete "$INSTDIR\uninstall.exe"
  Delete "$DESKTOP\闲鱼监控免费版.lnk"
  RMDir /r "$SMPROGRAMS\闲鱼监控免费版"
  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APPDIR}"
  DeleteRegKey HKCU "Software\${APPDIR}"
  ; data 目录（数据库/登录态/设置）默认保留，如需彻底删除请手动删除 $INSTDIR
  RMDir "$INSTDIR"
SectionEnd
