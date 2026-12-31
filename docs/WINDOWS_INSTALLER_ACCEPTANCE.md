# DUTPilot 当前用户安装版验证（2026-12-22）

## 交付边界

软件专项使用源码、临时目录和无业务程序的 NSIS 样例。正式包的静态验证与发布结果按版本单列。安装包名称为 `DUTPilot_Setup.exe`，配套摘要为 `DUTPilot_Setup.exe.sha256.txt`。原有 ZIP 留作构建校验和内嵌资源。V1.3.2 及更早的便携版用户首次升级须手动迁移。首个安装版定为 V1.3.3，包含 C600 组播回读和 ONU 注册预览提示修复。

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

## V1.3.4 正式构建与发布

- 2026-12-14，构建提交 `5ce46de9`。首轮完整门禁有两个本机回环测试遇到 WinError 10053，单独复跑均通过。重新暂存发布流程文档后，完整八类门禁通过。编译 498 个文件，覆盖 482 个源码文件。运行 3,945 项，跳过 9 项，286 项指定回归均已执行。提交钩子复用相同输入的有效凭证。
- Qt 原生测试使用非输入桌面。100% 首轮 234 项通过。125% 首轮会话管理刷新超时，随后两次整组复验分别出现模拟挂测停止、会话管理刷新超时，最终单独运行整组 234 项通过。150% 首轮两处均超时，双项复跑时模拟停止仍超时，随后整组 234 项通过。三档通过批次分别管理 718、711、716 个窗口，隔离违规为零。保留原断言与超时，分批结果不能视为一次三档全绿。模拟停止失败截图显示切回项目时按钮尚未启用。保留对间歇性超时及各档退出时 1 个 GC 未回收对象警告的跟踪。
- 使用标准构建脚本、CPython 3.9.10 x64 和 NSIS 3.13。前两批移动工作台目录时访问被拒，未登记或上传。第三批通过当前 PowerShell 进程的临时断点，在原脚本移动目录之前等待 25 秒，未改脚本或跳过检查。正式输出为 `dist/qt-v1.3.4-5ce46de9-r3/`。
- 归档与安装包静态检查通过。版本资源、安装与卸载内嵌资源、启动器、ZIP、CRC 与 SHA256 均通过核对。体积报告显示 ZIP 60.63 MiB，安装器额外占用 0.17 MiB，启动器 6.68 MiB，主程序 16.52 MiB，Qt 组件 26.14 MiB。主程序 PYZ 包含飞书 SDK 9.41 MiB。安装包由 94.88 MiB 降为 60.80 MiB，减少 35,732,758 字节，约 35.9%。超过 60 MiB 的告警已记录。
- [GitHub V1.3.4](https://github.com/oscarouxue-coder/Power_OnOff_Assistant/releases/tag/v1.3.4) 为唯一 Latest。草稿中两个附件的大小及 GitHub 返回的 SHA256 与本地一致。确认发布后删除 V1.3.3 Release 及附件，保留标签和源码历史。按新流程未重新下载附件或用源码客户端复验。构建机未启动成品、安装器或卸载器。

| 文件 | 字节数 | SHA256 |
| --- | ---: | --- |
| `DUTPilot_Setup.exe` | 63,753,395 | `fc9f41adbbc16fd7c2aabd80a516239df37b277565e3865b76f0c9dd5d5226d3` |
| `DUTPilot_Setup.exe.sha256.txt` | 86 | `6130df7e0fbf2fed6c14c314777c77cc4591fd8796a81b954b330b9c4e965df6` |
| 本地 `DUTPilot_portable.zip` | 63,572,009 | `88a4b6f4d4e7fddc64d32da4a66efed1d5679e4a3734738e7cf8b557ad23d40d` |
| 本地 `DUTPilot_portable/DUTPilot.exe` | 7,006,066 | `ef0763b7f7f359988e05bd5573016fcd6900f10a156a99fab3a956b00eb9ae2a` |

## V1.3.5 正式构建与发布

- 2026-12-14，构建提交 `4f3c1e39`。负责人批准本次代码提交及发布豁免完整基线。15 个 Python 文件编译、能力覆盖、业务专项 132 项、安装打包专项 3 项通过。Qt 更新相关 3 项在非输入桌面三档缩放各通过一次。未执行整套 Qt 迁移验证。
- 标准脚本使用锁定的 CPython 3.9.10 x64 与 NSIS 3.13。第一批移动工作台目录时访问被拒，未登记。第二批以进程内临时断点在移动前等待 30 秒，通过 `PACKAGE_ARCHIVE_OK` 和 `SETUP_STATIC_OK`。目录 `dist/qt-v1.3.5-4f3c1e39-r2/`，便携 ZIP 63,577,808 字节。安装包 60.81 MiB，比 V1.3.4 增加 5,636 字节，超过 60 MiB 仅告警。
- [初始化](https://github.com/oscarouxue-coder/Power_OnOff_Assistant/actions/runs/49310396861)写入 V1.3.4 清单，提交 `5aa050ba`。草稿附件大小及摘要匹配后发布 [V1.3.5](https://github.com/oscarouxue-coder/Power_OnOff_Assistant/releases/tag/v1.3.5)。[发布工作流](https://github.com/oscarouxue-coder/Power_OnOff_Assistant/actions/runs/49311463496)返回 `UPDATE_MANIFEST_VERIFIED v1.3.5 6aaae200ee116f74e949e0001d6bb4c664c06294`，与 updates 分支头相符。两份 JSON 与 Latest 元数据一致。随后删除 V1.3.4 Release 及附件，复核唯一 Latest 与历史标签。
- 未重新下载附件或运行源码更新客户端。构建机未启动新程序、安装器或卸载器。

| 附件 | 字节 | SHA256 |
| --- | ---: | --- |
| DUTPilot_Setup.exe | 63,759,031 | `2a9f47e1bbd3cd9bca21d4cdc715548c09cd51fe83a72234116c45f7073ac75f` |
| DUTPilot_Setup.exe.sha256.txt | 86 | `2c7b4d189741bb8e3066679d3a969910be11f8b66e9e085952d6f0748ccf76de` |

## V1.3.6 正式构建与发布

- 2026-12-22，远端 main、标签 `v1.3.6` 和构建提交均为 `f485f201259aac07833a898f7be4d9b8c41bd0dc`。完整提交门禁通过，运行 4,188 项，跳过 9 项，286 项指定回归全部执行。另有更新与安装相关 144 项、NSIS 样例 3 项通过。
- Qt 更新原生专项在 100%、125%、150% 非输入桌面每档通过 7 项，分别管理 22 个窗口，0 违规。各档退出时均提示 1 个 GC 未回收对象，并有旧 Qt 接口弃用提示。未运行整套 Qt 迁移专项。
- 标准构建使用锁定的 CPython 3.9.10 x64、PyInstaller 5.10.1、PySide6 6.8.3 及 NSIS 3.13。批次为 `qt-v1.3.6-f485f201`。已核对 Qt 目录的 261 个运行文件、6 份脱敏配置及空案例快照。便携 ZIP 63,715,797 字节，SHA256 为 `30311b153437cf0d95460f636acaa133cf8c5740db2696b9a1b98f4562889f08`。安装器及卸载器资源核验通过。安装包 60.94 MiB，比 V1.3.5 增加 0.13 MiB，触发体积告警。
- [正式发布](https://github.com/oscarouxue-coder/Power_OnOff_Assistant/releases/tag/v1.3.6)前后均核对两个附件的大小和摘要。[发布工作流](https://github.com/oscarouxue-coder/Power_OnOff_Assistant/actions/runs/51081964663)返回 `UPDATE_MANIFEST_VERIFIED v1.3.6 38b45716503bd21fae8f597271bcf8d555e7cf50`，与远端 updates 分支头一致。`latest.json` 和 `versions/v1.3.6.json` 与 Latest 生成的清单逐字节一致。删除 V1.3.5 Release 及其附件后复核唯一正式版和历史标签。
- 未重新下载发布附件或执行源码更新客户端。构建机未启动安装器、卸载器或新程序。异机操作和现场复验仍待确认。

| 附件 | 字节 | SHA256 |
| --- | ---: | --- |
| DUTPilot_Setup.exe | 63,897,271 | `5b39de15b0e44c4cd83baaf5d7ed9cfd3e6903e906999258cff6d06889780e81` |
| DUTPilot_Setup.exe.sha256.txt | 86 | `ebbbc3d8a91adb3bb13f9c282ae6e8fc8c32ad31be00335ab9544697d53b1809` |

## 待正式包异机验收

瘦身后的首个正式包还要在另一台电脑验证从 V1.3.3 更新、离线安装和修复。确认无需补装飞书 SDK，联网后复验飞书和钉钉；备份用户数据并移走原安装包，验证卸载入口不依赖下载文件。

1. 在另一台 Windows 10/11 x64 电脑使用普通用户，核对摘要并断网双击安装。验证无管理员提示、中文向导、默认目录与其他盘中文空格路径，分别勾选和取消桌面快捷方式。检查开始菜单及 Windows 卸载入口。未签名可能触发未知发布者提醒。
2. 备份原便携版、配置和项目，保留旧快捷方式，安全退出后手动安装。确认原工作区、项目、日志、AI 设置仍可用，未自动发起设备任务。从原安装包修复缺失文件，检查拒绝降级和错误目录。
3. 使用两个正式测试版本验证下载、校验、稍后、另存和重启。工作台运行时尝试手动覆盖及卸载，确认被拦截。忙碌时禁止更新，取消退出后原任务和项目会话保持。正常切换后核对 Windows 显示版本。
4. 在可恢复的测试环境模拟断网、空间不足、校验不符和新版工作区启动失败。核对原版本能启动、快捷方式未失效，上一可用版本保留。不同启动器接口须提示手动覆盖。
5. 卸载后检查程序登记和受管文件已移除，工作区、项目、修改过的文件与历史记录仍在。重新安装后核对数据。保留证据并按验收基线更新状态。

## V1.3.7 正式构建与发布

- 2026-12-23，V1.3.7 构建提交 `ed355430` 通过完整八类门禁。运行 4,213 项，跳过 9 项，286 项指定回归全部执行。612 个窗口受管，隔离违规 0 项。标签 `v1.3.7` 指向该提交。
- 批次 `qt-v1.3.7-ed355430` 使用 NSIS 3.13。便携 ZIP 63,735,294 字节，SHA256 为 `7545e3d262a632ece68d471221c5c8318e9a83a7dfdb767494b55ce0289e5bc1`。安装器和卸载器内容均通过静态复核。
- [DUTPilot V1.3.7](https://github.com/oscarouxue-coder/Power_OnOff_Assistant/releases/tag/v1.3.7) 仅上传本批两个附件，草稿及正式版摘要与大小均一致。[更新清单工作流](https://github.com/oscarouxue-coder/Power_OnOff_Assistant/actions/runs/51345880459) 输出 `UPDATE_MANIFEST_VERIFIED v1.3.7 49ad8e8d6cc3c854eb8ac4a0f6c7b717d826a33a`。已核对分支头、`latest.json` 和 `versions/v1.3.7.json`。
- 构建机未运行新程序、安装器和卸载器。异机安装、启动自动检查、更新、回退和卸载仍待现场复验。

| 附件 | 字节 | SHA256 |
|---|---:|---|
| DUTPilot_Setup.exe | 63,916,730 | `7b1d1b852a25395aa11c7aa5ae9b84f1357c1692200ca15bfc4c724ba9bfe10d` |
| DUTPilot_Setup.exe.sha256.txt | 86 | `2a29faa75fd95b3ace3c809f83174d05897a9cf453674dc73b758b988afbe59d` |

## V1.3.8 正式构建与发布

- 2026-12-31，构建提交 `9bfd5202` 通过完整八类门禁。运行 4,306 项，286 项指定回归全部执行，612 个窗口受管且隔离违规 0 项。标签 `v1.3.8` 指向该提交。
- 标准构建批次 `qt-v1.3.8-9bfd5202` 使用 CPython 3.9.10 x64、PyInstaller 5.10.1、PySide6 6.8.3 和 NSIS 3.13。通过 `PACKAGE_ARCHIVE_OK` 和 `SETUP_STATIC_OK`。便携 ZIP 为 63,852,093 字节，SHA256 为 `91d9880ae8678b77e0f1329cd5a7cbe45f1d0d1e981425afb7ba701a4d63785f`。
- 安装包为 61.07 MiB，超过 60 MiB 提示线。与已核验的 V1.3.7 比较，安装包增加 116,733 字节，便携 ZIP 增加 116,799 字节，主程序增加 111,998 字节，Qt 依赖体积相同。完整明细见构建目录的 `PACKAGING_REPORT.json`。
- 草稿和正式版的两个附件均通过大小和摘要核对。工作流输出 `UPDATE_MANIFEST_VERIFIED v1.3.8 c96fa6e236a7c4dfa90efd4f4fc4d4a8ec11d603`，与远端 `updates` 分支头一致。`latest.json` 和 `versions/v1.3.8.json` 逐字节匹配正式发布元数据。随后移除 V1.3.7 Release 及附件，复核新版为唯一正式 Release，历史标签均保留。见 [GitHub 正式版](https://github.com/oscarouxue-coder/Power_OnOff_Assistant/releases/tag/v1.3.8) 和 [更新清单工作流](https://github.com/oscarouxue-coder/Power_OnOff_Assistant/actions/runs/52886639463)。
- 构建机未运行新程序、安装器和卸载器。异机安装、启动自动检查、更新、回退和卸载仍待目标电脑复验。

| 附件 | 字节 | SHA256 |
|---|---:|---|
| DUTPilot_Setup.exe | 64,033,463 | `265e74ac2997f6f4db5f5d6af805d8dafc140622c6d9dd68d60f3c0eb5ee21de` |
| DUTPilot_Setup.exe.sha256.txt | 86 | `1bc7a7a1d5a4e8efc175fa8a46867f13d606b5332ae4379553c30fc66b5ae986` |
