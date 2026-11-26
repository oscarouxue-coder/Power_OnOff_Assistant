# 同项目多程控电源组合 — 映射与调度基础阶段验证

日期：2026-11-26；基准提交 `4cf8892f`。此前同一程控电源跨项目分通道登记和逐帧 COM 释放保留。当前不是完整功能候选；仅验证源码及模拟/隔离路径。

## 已验证的阶段

- 旧 INI 统一电源按项目 CH 同号兼容解析，不修改旧文件；独立格式保存回读、无效/部分绑定、重复物理输出、样机串口冲突以及旧入口防覆盖测试。
- 物理 COM/CH 的登记键与项目 CH 冲突定位；正式测试 Fake Telnet/SSH 初始化、循环、取消、写入失败及逐帧释放；独立续跑仅携带失败项目通道原绑定。
- Fake 单次动作的跨电源顺序和间隔；全包升级请求物理目标构造，不连接设备。

## 实际执行结果

| 检查 | 结果 |
| --- | --- |
| 映射、项目资源及 Qt 通道配置 | 47 项通过 |
| 映射、初始化、原电源服务、挂测和续跑 | 88 项通过 |
| 映射、旧引擎、续跑、项目、Qt 配置和执行适配 | 193 项通过 |
| 映射、受控能力、Qt 升级、串口升级、停止、全业务老化 | 167 项通过 |
| 旧提交入口防覆盖补充及焦点用例复核 | 99 项通过；GUI 守卫违规 0 |
| `verify_capability_coverage.py --update` | `CAPABILITY_COVERAGE_OK` |
| `verify_baseline.py` | 退出 1，3499 项，1 失败、9 跳过；编译 428 文件、源码覆盖 418 文件、能力覆盖、GUI 预检及协议不变量均通过 |

完整基线唯一失败为 `test_ai_chat_presentation.ChatPresentationTests.test_status_hover_does_not_open_popup_schedule_jobs_or_change_focus`，Clam 主题下 `AssertionError: None != <tkinter.Text object ...>`。随后纳入 99 项组合复核通过；不将局部复核表述为完整基线成功。运行期间观察到其他会话修改 Qt 主界面、主题、原生用例及文档，因此本次不是冻结源码验收。

### 三档 Qt 原生回归

`python scripts/verify_qt_migration.py --output validation/multi_power_combination_20261126/native` 实际退出 1。各档 164 项单测全部通过、各 765 个受管窗口、隔离违规 0、缺少必跑 ID 0，共 492 次测试通过；参见 [原始汇总](native/results.json) 及 [100%](native/scale-1/tests.txt) · [125%](native/scale-1.25/tests.txt) · [150%](native/scale-1.5/tests.txt)。但初始必跑清单为 162 项，数量强校验失败。通过 Git 核对发现 `HEAD` 已包含 `test_closed_workbench_releases_owner_refs_only_after_qt_disposal` 和 `test_closed_workbench_retains_owner_refs_when_final_archive_unconfirmed`，清单遗漏这两项。已补齐实际必跑测试 ID，保留数量门禁；使用修正后的 164 项清单对三个原始日志及隔离 JSON 重新核对，三档均证据匹配，无缺失、无违规。没有重新运行整个原生脚本或更改原始失败回执，因此正式门禁仍待下一轮冻结版本复验。失败批次的 433 张过程 PNG 保留，清理 0 张。

最新源码局部编译及 `git diff --check` 通过；并行 GUI 源码改动后能力快照检查一度失败，重新按现源码更新并复查，通过 `CAPABILITY_COVERAGE_OK`。必跑清单调整后的 `python scripts/run_tests.py test_qt_migration_contract test_power_channel_mapping` 17 项通过。

## 基础阶段结束时的待办（历史记录）

现阶段独立映射未开放生产界面：Qt 每行配置及候选过滤、保存确认、所有生产准入/全流程/受控能力联动、单次上下电禁止临时电源选择、完整端到端及现场验收仍待完成。禁止由旧统一 COM 入口使用或覆盖新格式。不修改项目真实配置、不操作真实设备、不打包或发布。

## 后续集成阶段（同日）

本阶段接续以上基础，已实施 Qt 环境配置逐行 COM/物理 CH、候选资源按行筛选及占用提示，确认后保存 v2，旧配置按同号回填且旧 Tk 禁止误读/覆盖。Qt 正式挂测、全流程、失败续跑、只读显示已保存绑定的单次上下电、全包升级及受控能力共用物理绑定；资源租约、项目版本、未保存配置拦截和原测试判据保留。检查了网卡改名、向导旧环境、串口诊断和项目概览的兼容读取路径。

- 新增真实配置服务的跨电源保存、重开和重复/部分/串口冲突拒绝；新增 Qt 执行 Fake 验证项目 CH01→COM101/CH3、CH07→COM102/CH2 的命令目标、资源租约和挂测目标，另拒绝未保存的映射交换。
- 相关 53 项专项通过。首轮完整基线 3502 项、1 项失败、9 跳过；失败是运行期间手工更新可读能力矩阵与生成器不一致，已修改生成脚本并重新运行 `--update`，结果 `CAPABILITY_COVERAGE_OK`。
- 首轮 Qt 100% 原生 164 项、1 项失败，原因是「显示所有网卡和串口」复选框横向扩展导致点击中心落在文字外；修正固定尺寸策略后，单项私有桌面复测通过、违规 0。该轮及随后的未完成轮次均保留原始证据，未伪造通过。
- 冻结代码正式复验采用 `python scripts/verify_baseline.py` 及 `python scripts/verify_qt_migration.py --output validation/multi_power_combination_20261126/native-frozen`。完整基线退出 0、`ALL CHECKS PASSED`：3502 项测试，287 项指定关键回归实际执行，编译 428 文件、源码覆盖 418 文件，能力覆盖、GUI 预检及协议不变量均通过。100% 档已报告 164 项通过，受管原生窗口 764、违规 0；其余档位待结果。比较冻结期间源码及测试差异文件的 SHA256，未发现变化。
- 同一冻结批次 125% 档 164 项中 1 项失败：既有 `test_qt_start_switch_stop_and_exit_wait_for_original_job` 未及时收到模拟停止回执；多电源新增场景正常，运行时 GUI 守卫违规 0。完整基线结束后，使用相同 125% 原生私有桌面、截图环境单独复验该失败用例通过（[复验证据](stop-recheck-125/tests.txt)）；尚不将单项通过替代完整档位。

### 最终 Qt 原生复验

| 缩放 | 测试 | 必跑缺失 | 原生受管窗口 | 守卫违规 | 证据 |
| --- | ---: | ---: | ---: | ---: | --- |
| 100% | 164/164 | 0 | 764 | 0 | [日志](native-frozen/scale-1/tests.txt) |
| 125%（全档复跑） | 164/164 | 0 | 764 | 0 | [日志](native-125-repeat/tests.txt) · [回执](native-125-repeat/result.json) |
| 150% | 164/164 | 0 | 764 | 0 | [日志](native-frozen/scale-1.5/tests.txt) |

三档完整通过证据合计 492 项。原 `verify_qt_migration.py` 进程因 125% 波动退出 1，[原始汇总](native-frozen/results.json) 保持原样；在完整基线结束且源码未变后，单独使用原脚本相同的 `run_gui_child`、五个测试模块、超时、指定 ID、数量及私有桌面证据核验完整重跑 125%，退出 0，并非只重跑失败用例。最后再次对比冻结源码及测试 SHA256，未发生变化。

保留界面证据：[100% 宽窗](native-frozen/scale-1/channel-editor-1100.png)、[100% 窄窗](native-frozen/scale-1/channel-editor-620.png)、[125% 宽窗](native-125-repeat/channel-editor-1100.png)、[125% 窄窗](native-125-repeat/channel-editor-620.png)、[150% 宽窗](native-frozen/scale-1.5/channel-editor-1100.png)、[150% 窄窗](native-frozen/scale-1.5/channel-editor-620.png)、[单次上下电界面](native-frozen/scale-1/single-power-selector.png)。以上是私有桌面/Fake 验证，不代表现场样机通过。

截图清理：核对本批独立验证目录绝对路径、Git 未跟踪状态及上述报告引用。原 1195 张开发过程 PNG 中，1188 张移入 Windows 回收站，保留上述 7 张；保留所有测试文本、JSON 和原始失败回执。不涉及产品图标、设计源文件或负责人现场验收截图。

仅临时项目和 Fake/Mock 验证，无真实电源、样机、平台操作或 EXE 打包。
