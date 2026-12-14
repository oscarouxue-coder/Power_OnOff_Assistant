# DUTPilot 当前用户安装版验证（2026-12-14）

## 交付边界

本轮使用源码、临时目录和无业务程序的 NSIS 样例。安装包名称为 `DUTPilot_Setup.exe`，配套摘要为 `DUTPilot_Setup.exe.sha256.txt`。原有 ZIP 留作构建校验和内嵌资源。现有 V1.3.2 便携版用户须在首个安装版发布后手动迁移。首个安装版定为 V1.3.3，包含 C600 组播回读和 ONU 注册预览提示修复。

## 软件检查

从主源码目录运行下列命令。NSIS 样例专项使用锁定的 Qt 打包环境，生成的临时安装器仅作资源读取，不启动安装器或程序，不修改真实注册表、快捷方式和工作区。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\build_line_check_assistant.ps1 -CheckOnly
python -X utf8 scripts/run_tests.py test_windows_install test_portable_update test_app_update test_app_update_ui test_capability_application test_portable_release test_retire_old_builds test_capability_coverage test_application_icon_package
& "$env:LOCALAPPDATA\LineCheckAssistant\qt-build-py39\Scripts\python.exe" -X utf8 scripts/run_tests.py setup_archive_probe -v
python -X utf8 scripts/verify_capability_coverage.py
python -X utf8 scripts/verify_qt_migration.py --output "$env:TEMP\dutpilot-setup-qt-20261214-a"
git diff --check
```

- 构建环境预检通过，NSIS 3.13 官方 ZIP 摘要与锁定值匹配。单独试验读取 70 MiB 模拟资源成功。
- 九组专项 132 项通过，包含升级、同版修复、拒绝降级、注册失败回滚、安装锁、旧快捷方式、卸载保留文件和 AI 下载限制。
- 另一个 NSIS 样例专项通过。使用两个虚拟版本的真实安装器容器，静态检查图标、普通用户权限、文件版本和内嵌 ZIP 一致性，走通本地模拟安装、更新下载、缓存内容复核和卸载。篡改后拒绝准备新版，缓存中修改过的文件保留。
- Qt 原生测试中的安装包使用模拟资源，验证实际窗口的下载、保留缓存、忙碌拦截、取消关闭与会话恢复。安装向导与 Windows 注册信息需要下列异机验收。

## 待正式包异机验收

1. 在另一台 Windows 10/11 x64 电脑使用普通用户，核对摘要并断网双击安装。验证无管理员提示、中文向导、默认目录与其他盘中文空格路径，分别勾选和取消桌面快捷方式。检查开始菜单及 Windows 卸载入口。未签名可能触发未知发布者提醒。
2. 备份原便携版、配置和项目，保留旧快捷方式，安全退出后手动安装。确认原工作区、项目、日志、AI 设置仍可用，未自动发起设备任务。从原安装包修复缺失文件，检查拒绝降级和错误目录。
3. 使用两个正式测试版本验证下载、校验、稍后、另存和重启。工作台运行时尝试手动覆盖及卸载，确认被拦截。忙碌时禁止更新，取消退出后原任务和项目会话保持。正常切换后核对 Windows 显示版本。
4. 在可恢复的测试环境模拟断网、空间不足、校验不符和新版工作区启动失败。核对原版本能启动、快捷方式未失效，上一可用版本保留。不同启动器接口须提示手动覆盖。
5. 卸载后检查程序登记和受管文件已移除，工作区、项目、修改过的文件与历史记录仍在。重新安装后核对数据。保留证据并按验收基线更新状态。
