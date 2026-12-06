# DUTPilot 原生助手挂测技能实施与验证记录

2026-12-03 · Qt 本机原生助手源码版

## 已交付的操作

| 操作 | 查询依据 | 证据不足时的答复 |
| --- | --- | --- |
| 夜间掉线复盘 | 本机昨晚 18:00 至次日 06:00 的有效心跳。核对运行批次、保存版本与诊断授权，将连续异常合并为一次掉线，可对照同批设备并回查观测编号。 | 标明有记录支持的次数和缺失覆盖。原会话的明细及编号沿用冻结时段，批次或权限变化时提示重新查询。 |
| 挂测前核对 | 开关机项目读取现有配置检查结果。持续供电老化项目预检保存计划。一起列出参测通道和当前任务。 | 返回具体缺项。已在准备流程中时显示当前待办，操作员可以继续原来的准备步骤。 |
| 升级后版本核对 | 查找同一项目和本机会话的原升级任务，逐台比对其结束后、目标映射一致的查询回执与预期软件版本。 | 标出缺映射、缺读值的设备。缺预期版本时追问，并将回答关联到原任务。每次核对只读已留存的记录。 |

## 如何积累可复用的经验

1. 在项目聊天里教一句实际问法，例如“以后我问「夜班交接」，先做同批对照，再报掉线次数，没采到数据的单列”。助手展示查询步骤、适用范围、输出顺序和模拟答复。
2. 回复“确认保存技能”后，新会话可复用这条教法。默认保存到当前项目。教法末尾写“本机通用”可供这台电脑上的项目共用。依次采用当轮明确要求、本项目教法、本机教法和内置技能。
3. 用“回放技能 夜间掉线复盘”检查保存问法和输出顺序。现场出现误解时，用原问题和正确的预期结果更新教法。涉及取数、作用范围或设备动作的差异，需要开发者用同类模拟证据补一条业务回归。
4. 使用“查看技能”“停用技能”或“恢复上一版技能”管理修订。同一版本的草稿发生并发冲突时，操作员查看新版本后可重新修订。

三份内置技能文件声明触发示例、步骤和输出结构。查询由已登记的本机只读能力执行。操作员教法只保存通用问法和已支持的偏好。挂测状态和 PASS/FAIL 由原任务服务维护。

### 技能咨询的实际模型复核

在源码版的临时工作台，先用模拟串口结果还原前一轮对话，再发送原问题“你会记录已经学会的技能吗？”。本机服务直接说明确认保存、跨会话复用及当前可选范围。

使用同一份已配置的 `deepseek-flash` 连接，在未选项目时问“如果我定个夜班交接的汇报顺序，明天另开一个聊天窗口，你还能照这个顺序来吗？”，在新建的模拟项目会话问“交接班时我喜欢先看掉线次数，这种汇报格式往后开个新聊天还能沿用么？”。两轮均实际请求模型，返回的说明分别对应未选项目和当前项目。两轮业务派发、草稿创建均为零。

## 专项验证

测试使用临时项目、SQLite 原任务和模拟观测。模型回复和设备操作均由测试替身提供。执行入口均相对于主源码目录。

| 验证 | 结果 |
| --- | --- |
| 工作台与项目会话、三个技能、项目授权、挂测准备、业务回执及覆盖清单 | 改动前的 49 项相关回归通过。8 个模块首次组合运行 148 项通过。共享工作区加入挂测启动补参逻辑后的组合复跑为 145/148，详见下面的启动预览回归。9 项技能专项在该工作区再次独立运行，全部通过。 |
| Qt 项目聊天真实交互 | 在 Windows 私有桌面分别以 100%、125%、150% 缩放输入教法、确认、用新问法核对挂测。每档通过 1 次，每次管理 2 个窗口，隔离违规 0。 |
| 对照三个固定问法 | 对“昨晚挂测稳不稳？”“今晚能不能开跑？”“刚才升级的两台都到目标版本了吗？”，原本地只读快捷判断均为否，技能选择分别命中三个预期工作流。该对照只测本地选择器。 |
| 误操作与证据复核 | 模拟模型将只读问法解释为启动，回放观察到的业务启动次数为 0。重复核对版本产生的新派发为 0。模拟用户称掉线三次，实际复盘给出两个离线区间。另验证了同批同时掉线、观测不足、点名单台、本轮取消及原任务继续运行。 |
| 能力清单与交付清单 | 用 `scripts/verify_capability_coverage.py --update` 更新后由普通检查复核。Qt 构建清单已包含三份资源，验包脚本会核对它们与源码逐字节一致。 |

相关测试命令为 `python scripts/run_tests.py test_native_skills test_qt_workspace_chat test_qt_global_project_access test_qt_power_setup test_qt_native_business test_qt_channel_evidence test_capability_devices test_capability_coverage`。原生窗口用例是 `qt_workbench_probe.QtProjectWorkspaceTests.test_qt_native_skill_teaching_and_readonly_replay_in_project`，通过 `run_gui_child` 在非输入桌面运行。

### 启动预览回归

共享工作区的启动流程新增 `QtExecutionAdapter.missing_power_setup`。三个原有测试创建没有保存接线的空台架，预期打开原预览或提示指定 DUT 无效。复跑时新流程先询问接线，导致两个断言失败、一个测试读不到预览对象。受影响用例均在 `test_qt_workspace_chat.WorkspaceChatTests` 中。

- `test_workspace_power_request_routes_to_original_preview_after_model`
- `test_workspace_power_select_project_continues_original_request`
- `test_workspace_power_consult_and_invalid_target_do_not_prepare`

在独立测试进程中只把该新增检查的返回值设为“配置齐全”，以上三项均通过，且测试记录了三次检查调用。随后按正常入口单独复跑这三项，指定 DUT 无效的用例已通过，其余两项仍在空台架收到接线追问。此次技能改动的只读用例在两种启动流程下均通过。

另对本轮涉及的 19 份源码、测试、验证脚本及构建规格做编译语法检查，核对新增文件格式、文档链接、能力清单和 Git 差异格式，均通过。

## 实施文件

以下按主源码目录列出，根目录文档另列。

| 用途 | 文件 |
| --- | --- |
| 内置技能 | `assets/ai_skills/night-review/SKILL.md`、`run-readiness/SKILL.md` 和 `upgrade-check/SKILL.md`，均在同一技能目录下 |
| 技能内容、会话教学和证据 | `src/services/native_skill_catalog.py`、`workspace_skills.py`、`native_skill_evidence.py` |
| 会话及能力接入 | `src/services/qt_workspace_chat.py`、`workspace_model_turn.py`、`capability_catalog.py`、`capability_jobs.py`、`qt_incident_review.py`、`src/models/qt_ai_chat.py`、`src/ui/qt/ai_chat_controller.py` |
| 验证和构建登记 | `tests/test_native_skills.py`、`test_qt_workspace_chat.py`、`test_qt_channel_evidence.py`、`qt_workbench_probe.py`、`scripts/verify_baseline.py`、`verify_qt_migration.py`、`verify_capability_coverage.py`、`verify_slim_package.py`、`capability_gui_actions.json`、`line_check_assistant/packaging_specs/DUTPilotQt.spec` |
| 操作与交接 | 主源码目录的 `line_check_assistant_README.md`，仓库根目录的 `CAPABILITY_COVERAGE.md`、`PROJECT_STATUS.md`、`ACCEPTANCE_BASELINE.md`、`DEVELOPMENT_LOG.md` 和本记录 |

## 待现场验收

请负责人用实际模型，在新会话中使用未参与开发的现场问法，记录技能命中数、总问法数及需要澄清的原因。用一个真实跨夜批次核对掉线时刻、原始引用及取消读取后的任务状态。另用一个已有升级与读回的批次，逐台核对版本和原任务编号。较早记录若缺少可证明的目标映射，会保留“待核实”。

本轮无真实设备操作，未打包、未提交 Git，未触发提交完整基线。该批次未生成过程 PNG，清理数量为 0。
