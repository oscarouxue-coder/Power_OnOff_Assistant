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

## V1.3.3 正式构建与发布

- 构建提交和标签 `v1.3.3` 指向 `4b1ff69bf6c7051733a9a0987fbe71ebe5c71aa6`。提交门禁 3,904 项，跳过 9 项，286 项指定回归全部实际运行，八类检查通过。构建使用干净提交，标准脚本的两个目录参数分别为 `dist/qt-v1.3.3-4b1ff69b` 和 `build/qt-v1.3.3-4b1ff69b`。
- 三档 Qt 私有桌面每档 231 项。100% 首轮通过。125%、150% 首轮会话管理刷新等待超时，150% 首次整组重试也有同样情况。保留原断言，单项及两档整组分别复验通过。三档通过批次分别管理 695、702、693 个窗口，隔离违规为零。各档退出有 1 个 GC 未回收对象警告。该间歇性超时和警告仍需观察。
- 版本更新和 ONU 变更合并后，另按三档各运行 3 个更新、3 个 ONU 注册相关原生用例，全部通过。整组验证分批完成，不能视为同一次三档全绿。
- 标准构建生成内部 ZIP 70,806,595 字节，摘要 `174b5879b0ed01b74a682d53f66a8bc0091939d2dbdd4fea4dd48a46649f0e20`。实际安装器的只读资源与 ZIP 一致，另将 253 个运行文件提取到临时目录核对清单。未运行安装器、卸载器或 DUTPilot EXE。
- [GitHub 正式版](https://github.com/oscarouxue-coder/Power_OnOff_Assistant/releases/tag/v1.3.3) 草稿附件与公开匿名完整下载均匹配下表。源码客户端用 1.3.2 作为对照版本，成功识别、下载和校验安装包，用 1.3.3 查询返回已是最新。已发布的旧便携客户端仍须首次手动迁移。删除旧 Release 后复核仅剩 V1.3.3 Latest，V1.3.2 与 V1.3.3 标签均存在。

| 附件 | 字节 | SHA256 |
| --- | ---: | --- |
| `DUTPilot_Setup.exe` | 99,486,153 | `f3409fae0b2b542be70dc2d148e0e4f3613990f2e1dd46960a9f596e8269e98b` |
| `DUTPilot_Setup.exe.sha256.txt` | 86 | `c6bf39402ef953fa6dea2151295bb14a814be5312bcd823ae5128fa24e996df9` |

## V1.3.3 发布后的构建瘦身专项

- 标准构建保留格式 1、启动器接口 1、NSIS 3.13 和原有发布附件。通过独立输入目录分析启动器依赖。便携 ZIP 内仅根启动器改为原样存储，保留版本目录内的主程序和完整飞书 SDK。
- 构建时读取 ZIP 本地文件头，核对启动器位置、长度、实际内容和摘要。检查安装器及卸载器的 NSIS 指令均含受核验的启动器摘要，禁止再次嵌入独立启动器。按锁定格式重建卸载器并核对 CRC、元数据及内嵌 ZIP。运行时各从自身资源提取维护副本，核对长度和 SHA256 后保持只读占用直至维护结束。
- 环境预检、安装更新与归档等八组专项 132 项通过。上方锁定环境的 `setup_archive_probe` 现含 3 项，覆盖依赖分析、模拟安装更新卸载、静态资源提取与篡改拒绝。临时随机数据样例中 ZIP 66.02 MiB、安装器 66.19 MiB，触发告警后仍完成检查。样例不含业务程序，不能据此推算正式包的最终大小。
- 下次标准构建复核 `size_report`、`main_pyz_top_bytes`、`uninstall_archive_verified` 和上一有效报告。安装包大于 60 MiB 时只告警，完整性异常仍须终止构建。未改动已发布 V1.3.3。打包机没有启动安装程序、卸载程序或工作台成品。

## 待正式包异机验收

瘦身后的首个正式包还要在另一台电脑验证从 V1.3.3 更新、离线安装和修复。确认无需补装飞书 SDK，联网后复验飞书和钉钉；备份用户数据并移走原安装包，验证卸载入口不依赖下载文件。

1. 在另一台 Windows 10/11 x64 电脑使用普通用户，核对摘要并断网双击安装。验证无管理员提示、中文向导、默认目录与其他盘中文空格路径，分别勾选和取消桌面快捷方式。检查开始菜单及 Windows 卸载入口。未签名可能触发未知发布者提醒。
2. 备份原便携版、配置和项目，保留旧快捷方式，安全退出后手动安装。确认原工作区、项目、日志、AI 设置仍可用，未自动发起设备任务。从原安装包修复缺失文件，检查拒绝降级和错误目录。
3. 使用两个正式测试版本验证下载、校验、稍后、另存和重启。工作台运行时尝试手动覆盖及卸载，确认被拦截。忙碌时禁止更新，取消退出后原任务和项目会话保持。正常切换后核对 Windows 显示版本。
4. 在可恢复的测试环境模拟断网、空间不足、校验不符和新版工作区启动失败。核对原版本能启动、快捷方式未失效，上一可用版本保留。不同启动器接口须提示手动覆盖。
5. 卸载后检查程序登记和受管文件已移除，工作区、项目、修改过的文件与历史记录仍在。重新安装后核对数据。保留证据并按验收基线更新状态。
