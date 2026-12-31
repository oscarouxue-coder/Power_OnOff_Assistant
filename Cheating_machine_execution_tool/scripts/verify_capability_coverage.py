"""Fail on unreviewed GUI actions; retain explicit pending business coverage.

After reviewing a GUI change, --update records the new action manifest and regenerates
the readable matrix. It never labels a pending business as implemented.
"""
import argparse
import ast
import hashlib
import json
from pathlib import Path
import sys


def gui_actions(root):
    paths = sorted((root / "src/ui").rglob("*.py")) + [root / "line_check_assistant/app.py", root / "line_check_assistant/pipeline_window.py"]
    result = []
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        # Capture helper changes too; an unchanged button can route into a changed
        # business helper. A reviewed snapshot must not silently miss that change.
        file_code_sha256 = hashlib.sha256(ast.dump(tree, include_attributes=False).encode()).hexdigest()
        functions = {node.name: ast.dump(node, include_attributes=False) for node in ast.walk(tree)
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            keywords = {k.arg: k.value for k in node.keywords if k.arg}
            function = ast.unparse(node.func)
            qt_menu_callback = function.endswith('.addAction') and len(node.args) > 1
            if "command" not in keywords and not function.endswith((".bind", ".trace_add", ".connect")) and not qt_menu_callback:
                continue
            value = ast.dump(node, include_attributes=False)
            callbacks = sorted({n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute) and
                                isinstance(n.value, ast.Name) and n.value.id == "self" and n.attr in functions})
            result.append(dict(file=path.relative_to(root).as_posix(),
                file_code_sha256=file_code_sha256,
                action=hashlib.sha256(value.encode()).hexdigest(), expression=ast.unparse(node),
                callbacks={name: hashlib.sha256(functions[name].encode()).hexdigest() for name in callbacks}))
    return sorted(result, key=lambda item: (item["file"], item["action"]))


def conversation_matrix(catalog):
    """Inspect registered source contracts in an empty temporary project. Never execute a handler."""
    from tempfile import TemporaryDirectory
    from types import SimpleNamespace
    from src.services.chat_business_catalog import conversation_entries, feature_destination, register_help, routed_products
    from src.services.chat_project_management import ChatProjectManagement
    from src.services.chat_project_configuration import ChatProjectConfiguration
    from src.services.capability_service import CapabilityService
    from src.services.capability_ai_data_service import AiDataCapabilities
    from src.services.qt_service_aging import QtServiceAging
    from src.services.power_round_evidence import register as register_round_evidence
    from src.services.qt_channel_configuration import QtChannelConfiguration
    lines = ['', '## 本机双引擎及项目直连聊天', '',
             '下表按默认模块的注册信息生成。实际对话还会核对当前模型、项目类型、来源、通道和资源权限。'
             '人工项由操作员在对应入口完成，任务查询和安全停止复用原任务编号。', '',
             '项目对等入口另取目标机 capability_ids 和 channel_ids 的交集。表内列出可申请的业务接口，实际调用逐项复核目标项目、平台和本机授权。',
             '', '| 业务 | 原生 Agent / ZCode | 钉钉直连 | 飞书直连 | 项目对等入口（须在白名单内） | 本机办理位置 |',
             '|---|---|---|---|---|---|']
    with TemporaryDirectory(prefix='dutpilot-route-check-') as tmp:
        root = Path(tmp)
        runtime = CapabilityService(root / 'jobs', None, lambda: {}, tool_root=root,
            enabled_modules=('devices', 'parameters', 'onu', 'configuration', 'channels',
                             'notifications', 'observations', 'updates', 'ai_data'))
        try:
            execution = SimpleNamespace(capabilities=runtime, context=SimpleNamespace(history=root), _log=None)
            register_round_evidence(runtime)  # The synthetic service has no live project context.
            ChatProjectManagement(execution)
            ChatProjectConfiguration(execution)
            register_help(execution)
            QtServiceAging(execution).register()
            QtChannelConfiguration(None, execution.context, runtime, lambda: False, adapter_rename=True)
            AiDataCapabilities(runtime, SimpleNamespace(store=None))
            sources = [{spec.capability_id for spec, _ in routed_products(runtime.registry, source)}
                       for source in ('local', 'dingtalk', 'feishu')]
            for row in catalog:
                cells = []
                for source, live in zip(('local', 'dingtalk', 'feishu'), sources):
                    entries = conversation_entries(row, live, source)
                    if source == 'local' and row['feature_id'] in ('ai.native_skills', 'ai.native_skill_teaching'):
                        cells.append('本机原生会话')
                    else:
                        cells.append(' / '.join(entries) or '原入口办理')
                remote = [key for key in conversation_entries(row, sources[1] | sources[2], 'feishu')
                          if key in sources[1] | sources[2] or key in ('cancel_job', 'get_job_status')]
                cells.append(' / '.join(remote) or '原入口办理')
                lines.append('| ' + ' | '.join([row['feature_id'], *cells, feature_destination(row)]) + ' |')
        finally:
            runtime.jobs.close()
    return lines


def render_matrix(catalog, actions):
    connected = sum(r["status"] == "connected" for r in catalog)
    pending = sum(r["status"] == "pending" for r in catalog)
    manual = sum(r["status"] == "manual_control" for r in catalog)
    partial = sum(r["status"] == "partial" for r in catalog)
    lines = ["# Capability Coverage Matrix", "", "本表由 scripts/verify_capability_coverage.py 生成；登记、自动化验证和现场验收分别判断。",
             "", f"业务清单 {len(catalog)} 项；已有接口 {connected} 项；部分接入 {partial} 项；待接入 {pending} 项；人工控制面 {manual} 项。",
             "现有诊断/交互接口不代表该组所有管理动作已开放；部分接入见限制列，不将分组数字称为最终覆盖率。",
             "", "| 功能ID | GUI业务 | 真实入口 | 业务实现 | AI接口 | 状态/限制 | 资源/风险 | 自动化测试入口 |",
             "|---|---|---|---|---|---|---|---|"]
    for r in catalog:
        lines.append("| " + " | ".join((r["feature_id"], r["name"], r["gui_entry"], r["service"],
                      r["capability_id"] or "待接入", r["status"] + "：" + r["reason"], "/".join(r["resources"]) + "/" + r["risk"],
                      ', '.join(r['tests']) + '；Windows/真实模型及设备待验收' if r['tests'] else '待接入/人工控制，无执行验收')) + " |")
    lines += ["", "## GUI动作审查", "", f"当前审查快照包含 {len(actions)} 个按钮/菜单/绑定/变量回调。新增或改变入口会使门禁失败。",
              "界面辅助动作（窗口显隐/最小化/置顶/滚动/复制/显密/清屏等）不计业务覆盖；动态控件须结合运行测试复核。",
              "Qt 拦截提示的「前往确认」是本机定位动作，使用原请求项目与结构化目标打开配置、对象或任务视图。保存、执行和人工批准继续使用原业务入口及权限检查。",
              "Qt 原生助手的遮挡输入由本机操作员填写，只补当前请求缺失的登录资料。版本续查复用原项目的 device.version 能力与逐次准入。诊断补充消息只更新当前任务，不授予取证或操作权限。",
              "", "## 当前阶段", "", "固件升级与基础设施是首批；待接入条目保持，不能将首批通过表述为Full Capability Agent已经完成。",
              "暂停/恢复不是已存在的通用测试接口；SSH目前属于旧挂测路径。原始字节归档及A7有界缓冲不在本轮。",
              "", "## Qt迁移入口审查", "",
              "独立工具和项目工具共用六项原业务入口。独立模式的目标选择、已保存版本读取、密码留存和更换配置由本机操作员确认，不新增远程能力或授权。",
              "工作台统计筛选、模板索引、交接摘要复制和新文件导出属于本机人工操作，依赖当前窗口选择和本地剪贴板或文件对话框。型号模板复用原项目向导与 ProjectModelPresets，项目复制仍用原独立项目服务。",
              "Qt 项目阶段切换、异常定位、日志跟随和任务状态提示属于本机阅读操作。「记录与交接」菜单的「任务与日志」使用当前项目的任务库，复用原任务定位和日志查询。运行监控区的「历史失败」和「当前异常」详情读取当前项目及批次的回执。准备页工具和交接摘要复用已有动作。逐台启动核对、草稿选择、安全停止和资源刷新保持原业务准入及人工确认。",
              "紧凑卡片、日志收起预览、任务详细信息和向导返回修改属于本机展示及草稿导航。异常详情快捷操作复用下述原项目入口，不直接执行设备操作。",
              "通道及异常快捷入口只定位原窗口、历史库或准备未发送的问题。任务回执按原项目和任务查询，不改变配置、审批、任务停止和资源准入。AI 业务继续使用原受控能力。",
              "界面字号属于本机显示偏好，由操作员从全局设置选择。两处菜单共享选择，只更新 Qt 排版与本机偏好。",
              "Qt 信号、菜单及子目录界面纳入动作快照。本机双引擎和项目直连的普通项目管理复用 WorkspaceService 与 ProjectStore。打开、另存和导入的工作台错误提示只供本机确认，关闭提示不会接管锁或重新执行请求。旧配置导入沿用原备份与转换，启用平台和授权远程项目仍由本机操作员确认。",
              "独立组件展示页（--showcase）中的控件只操作窗口内的示例数据。该预览没有项目上下文或业务绑定，属于本机展示交互。",
              "工作台改版预览（--visual-preview）以同一组模拟快照对比当前版与改版。切页、确认和日志筛选属于本机展示交互，模拟起停只显示窗口反馈。",
              "高频业务窗口评审从独立工作台预览打开。串口、升级、DUT、测试项和通道配置窗口使用示例快照，窗口交互不接入真实项目或业务控制器。",
              "持续供电老化的本机向导可将已选业务配置成现场采集来源。service_aging.start 绑定保存的计划与本批 DUT，按清单读取本地观测文件；人工检查仍走 service_aging.record。",
              "Qt自动开关机、环境检查与三项全流程复用aging.start、network.line_check及pipeline.start，通过原CapabilityService、Jobs和资源准入。单独环境检查按网卡、本机源 IP、样机和串口占用核实并行条件，确认后重新核验。全流程本机明确选择三项，复用Qt串口终端逐个预启动已确认通道，日志目录和工序绑定项目。停止只取消当前Qt准入的原任务，不接管旧GUI批次。",
              "Qt单次自动上/下电通过仅本机界面可用的power.qt_single和一次确认令牌绑定项目、通道、已保存的实际电源 COM/物理 CH 及方向，沿用原Jobs资源准入和单次电源服务，不允许临时切换电源。全空绑定仅记录人工重启确认。通用power.on/off复用同一项目映射与资源准入。Qt channels.editor.preview/save 接收每行映射，旧统一 COM 写入能力不能覆盖独立映射，未扩展设备访问权限。",
              "Qt 单次上/下电入口按已登记的同工作区设备任务类型准入；空闲项目可独立选择参数表，保存写参、升级和 ONU 本地配置。实际设备操作分别保留本机确认和原业务准入。",
              "最近项目菜单和聊天使用原工作区记录，移除仅改记录文件，项目仍保持打开。新建、打开、保存快捷键复用原菜单动作。在 Windows 中显示项目目录由本机操作员触发。",
              "Qt选择导入的接入配置沿用 projects.imported_connection 本机人工控制面。只展示来源标签，保存前复核候选、当前配置和停用状态，沿用原加密存储和连接占用保护。",
              "Qt任务历史保留原结果、事件和原有核实依据，可对本进程运行中的原任务请求安全停止。Tk 兼容入口保留 projects.resolve_unknown 和 jobs.resolve_unknown。",
              "Qt工作台、本机 AI 和项目群内明确发起的业务复用同一资源准入。程序确认旧进程已退出及相关锁已释放后自动清理旧占用。新请求继续走原权限、审批和业务确认，同一请求仍关联原任务。",
              "Qt任务历史可以分页查看旧工作台运行记录。只读取已打开项目的原 GUI 运行记录，历史页没有设备控制操作，业务任务和事件继续使用原项目 Job 库。",
              "Qt AI 模型连接复用 ai.profiles、ai.source_ip、ai.models_test 对应的原共享模型存储、全局选择、出口枚举与模型客户端。本机配置编辑及加密密钥写入只出现在人工控制面。模型连接页分别测试原生和 ZCode 的无项目资料样例。本地聊天按所选引擎直接请求，执行设备工具时核对原有授权。",
              "通过工作台顶栏打开 Qt AI 助手，可通过对话切换或清除默认项目。会话能引用已有项目回执，目标项目内的对话与证据复用 AiConversationService，工作区公共操作见下表。本机环境读取调用 PcConversationExecutor，项目监控和多通道排查分别使用 AiMonitorService 和 AiBatchService。",
              "Qt 实时 AI 日志复用既有主界面摘要规则，在显示交接缓冲前压缩已知正常过程并保留可辨识异常。工作区归档仍保存原服务已过滤模型密钥的原文。显示处理不授予采集、执行或远程权限。",
              "Qt AI 会话与 Tk 共用原 Markdown 展示解析，链接和未支持标记保持为文字。会话状态与正文独立刷新。Enter / Ctrl+Enter 复用现有发送入口，Alt+Enter 插入换行；模型与设备权限沿用原入口。",
              "Qt 排查进展沿用当前项目及所选会话的留存记录，使用与 Tk 共用的只读展示逻辑。查看进展属于本地人工查阅，不启动诊断和采集。",
              "Qt 会话权限查询由本机操作员发起，通过原会话权限服务核对偏好、有效模式和取证资格，归入人工控制面。",
              "本地原生会话的公开互联网授权属于人工控制面。web.search、web.open、web.time 共用会话与模型连接授权，公开检索、原文和授时回执分别显示实际来源。",
              "原生全局会话由操作者选择三档权限，跨项目沿用同一会话授权。项目监控独立使用 diagnostics.qt.configure。项目操作在执行前复核实际目标、授权版本和资源状态。",
              "全局会话对明确的 DUT 请求使用当前会话权限，在原项目服务核对目标与配置。确认只恢复对应请求。历史独立项目聊天沿用原有诊断授权入口，项目监控保持自己的策略。",
              "Qt 具体操作审批由本机操作员核对所选项目会话、操作编号与指纹，然后调用原审批服务。",
              "Qt 统一会话管理列出全局会话和独立项目历史。删除全局会话时，关联项目均可访问且空闲则同步删除关联聊天。任一项目目录不可用时只删除工作台记录，保留各项目聊天。项目历史和跨来源多选先核对名单，再按原归属逐条办理。“清空当前来源”只作用于一个选定来源。此管理入口属于本机人工控制面。",
              "Qt 诊断报告复用 ai.reports 对应的项目报告库、标题服务、删除保护和原报告接手服务。状态同步和已恢复留证折叠仅供本机阅读，不启动诊断。全选限可见条目，清空包含折叠项，批量删除复核确认名单。旧报告由本机确认同通道目标并复核当前快照，接手只创建留存会话，主动诊断通过本机确认的当前通道会话进入。",
              "软件平台由本机项目向导保存，随批次档案冻结。实时异常可通过 ai.reports.read 读取带时间的观测；监控和带教查询使用 diagnostics.qt.configure 已确认的当前授权。diagnostics.qt.incident_teaching 绑定报告会话与通道，方法发布、停用和回退属于本机操作员控制面，依据独立回放和版本确认。",
              "Qt 已确认案例沿用 ai.cases 的共享库、版本检查和启停/删除服务。从报告仅关联来源，新增和修订需操作者填写五项事实并本机确认，属于 ai.case_confirmation 人工控制面。",
              "安装版工作台每次启动及运行期间每 24 小时通过 AppUpdateService 仅读取正式版清单，源码调试时停用。角标、已读和提示属于本机显示状态，后台检查不创建 AI 下载授权。保留「全局设置 → 检查更新…」入口，测试见 test_app_update_schedule.py、test_update_manifest.py 和 qt_workbench_probe.py。",
              "Qt 检查与下载共用 updates.check / updates.download 的更新服务。普通检查优先读取版本清单，共享短时缓存与限流等待。Qt「重新检查」额外核对 Latest。AI 下载沿用同一身份的成功检查结果，保留清单与校验文件的对应关系。安装版支持缓存和另存已核验的安装包，兼容历史 ZIP。AI 只能按权限检查和下载到受控工作区，不执行安装器。重启切换、首次配置迁移与项目重新定位由本机操作员确认。",
              "Qt 设备管理复用 resources.refresh 的只读主机枚举，并显示已有通道和资源保护记录。逐 DUT 的 ADB 标识由本机向导声明，租约使用冻结的配置。",
              "Qt 网卡改名从通道选择触发，channels.editor.rename_* 只供本机 GUI。确认绑定网卡 GUID、项目通道草稿及新名称，复用原单次 Windows 改名和回读，复核后同步所有打开项目。确认未知时保留原资源保护。本机 AI 和远程的 network.rename 权限未扩大。",
              "Qt失败轮次续跑以原PowerTestResumeSession判定通道资格。aging.qt_resume.confirm仅限本机逐条确认。运行中复用原批次，结束后按确认顺序逐条复核并由aging.resume任务取得原通道资源。安全停止或关闭时取消等待项，等待项不自动恢复。沿用原提交、版本预检、控制队列和停止服务。保留原批次结论及其他通道进度。",
              "Qt 新项目的「测试项」列表为空，添加按钮打开统一表单，按查询类型选择模板，默认使用 LAN MAC。"
              "手填命令选择「自定义命令」，添加或复制经表单确认后直接启用，保存后写入项目。"
              "configuration.editor.*仅供本机界面保存、恢复和校验草稿，新命令检测随项目版本和运行快照保存，旧命令仅用于兼容入口与旧批次。"
              "确认后的开关机任务在 Ping 和登录成功后按已保存的适用 DUT 执行命令检测。pretest.editor.*冻结命令和 Telnet 草稿、"
              "属性项草稿、已保存 DUT 通道映射及本次选择，每个适用检测项执行一次。命令判断复用原服务，关闭先停并等待收尾。"
              "属性项复用只读查询和固定判据，按本次所选 DUT 核对已确认并保存的基准，任一适用项缺少有效基准时整批拦截。"
              "属性结果仅写入预备测试任务回执和执行日志。pretest.editor.* 仍是本机确认入口，通用 pretest.start 保留已保存命令的入口。"
              "与其他项目正式挂测并行时，预备测试按本次有适用检测项的通道核对并锁定样机、网卡、串口和本机源 IP，执行前复核。"
              "新增、编辑、排序及属性设置使用本机界面。自定义命令可按 DUT 填写不同期望值，同一判断服务在两种执行入口按快照解析。"
              "Excel 粘贴仅更新本机编辑草稿，预备确认可查看所选 DUT 的期望值。"
              "AI 准备挂测仅核对启用项数量，不把旧命令改写为新规则。version.editor.* 及 notifications.editor.* 沿用相同的草稿、范围及确认。",
              "测试项空白区域的「加载默认检查项」和「保存为默认检查项」通过 configuration.editor.check_defaults_load / check_defaults_save 访问本机用户共用模板，仅本机 GUI 可操作。"
              "保存模板采纳当前列表定义，加载只替换项目草稿。逐 DUT 模板保留命令与判据，补齐 DUT 和期望值后才可保存项目或执行预备测试。"
              "其他项初始适用于全部 DUT，属性项使用新的标识及基准。"
              "专项验证见 test_qt_configuration_service.py 和 qt_workbench_probe.py。",
              "属性一致性配置使用 configuration.editor.*，在两类正式挂测和本机预备测试中按各自任务执行。"
              "属性登录方式和总尝试次数常驻于添加和编辑表单，启用按检测项设置。"
              "UBUS 使用独立凭据，Telnet 使用项目快照并限于只读属性查询。保存、采集和启动均校验所选方式。"
              "新任务、基准采集与预检共用模板固定判据和已确认的挂测前采集基准，未知结果沿用记录处置。"
              "主表默认显示已启用项，按检测项和 DUT 展示最近属性记录摘要。右键「查看属性记录」共用检测项和 DUT 筛选。"
              "当前基准从已保存项目版本读取，核对项目、DUT、检测项和基准批次。检测记录通过 "
              "configuration.editor.property_history 筛选、分页，property_export 导出项目记录，两者仅供本机操作。"
              "属性一致性检测项右键「获取基准值」发起项目级挂测前采集。"
              "property.editor.capture/stop/confirm 仅供本机操作员确认，复用原 Job、通道和网卡租约。",
              "Qt测试配置页面恢复草稿由本机configuration.editor.checkpoint保存，按项目和版本加密。恢复或清除需本机选择。恢复只回填窗口，沿用现有保存校验和准入。",
              "Qt通道编辑通过channels.editor.*仅gui来源预览/确认，数据投影复用原ChannelCapabilities.prepare/commit及ChannelConfigStore，仍只写已选通道。添加DUT及点击编号切换勾选均为本机窗口内的草稿编辑，保存时补齐原16槽位，沿用同一预览与确认。主工具栏和通道编辑器共用本机只读串口/网卡枚举，串行读取独立于项目控制队列，保留选择和失败来源的上次清单。工作区空闲时核对身份登记，活动租约由原任务和准入服务维护。常规保存只提交授权范围内的配置；矩阵/列表共用实际快照。",
              "主界面环境配置中的旧 DUT 绑定、移出本批和通道 DUT 信息编辑仅供本机操作员使用。它们随 channels.editor.preview/save 核对并同版提交，保留原历史和资源范围。",
              "Qt串口窗口通过serial.terminal.*仅gui来源共享原SerialSessionManager/PySerialSession：显示不打开COM，监控/手动发送/停止由后台执行；选中标签直接按Enter复用原preview_send/send流程，未打开时先打开当前串口，危险命令本机确认；关闭只释放自己的所有权，升级控制锁及实际收尾保护保留。显示缓冲有界，原日志独立落盘。诊断快照通过serial.terminal.diagnostics读取原会话的近期接收数据及程序内占用状态。升级和写参串口路径已接入本机自动只读观察，模型会话实时串口联动待接入。",
              "Qt 串口正文和底部命令框各自编辑草稿。按 Enter 仅从当前入口整行提交到 serial.terminal.preview_send / send，继续执行端口占用检查和危险命令确认。",
              "Qt串口标签右键打开日志保存路径复用serial.terminal.folder本机人工控制面，核对窗口令牌及目标VLAN/COM后定位实际日志目录，无落盘文件时使用当前配置目录；不允许AI/远程调用，不改变串口监控及日志写入。",
              "Qt 串口和 DUT 的窗口状态由当前项目的本机界面保存，复用原 UI 状态文件。包含尺寸、位置和 DUT 各页状态区高度。保存偏好不调用设备执行、AI 或远程控制能力。",
              "Qt 的全流程、测试项配置、样机升级、写样机参数、ONU 注册和通道重试历史沿用当前项目原 module_windows.json 的宽高记录。窗口偏好通过已有后台工作线程合并保存。",
              "Qt日志范围根据实际项目、完整Job ID和原结构化通道字段筛选。实时批次仅追加匹配行及移除超出显示上限的记录。导出由本机文件选择发起，使用触发时的筛选快照，只写入用户选定的新TXT，原日志、任务和AI访问范围保持。",
              "Qt 通道右键菜单打开开关机结果日志或本次 WiFi 日志。定位沿用 latest_power_test_result_log / current_wifi_log，只将已校验的项目日志路径交给 Windows 文件关联。本机打开动作不授予 AI 或远程桌面操作能力，日志读取仍由原受控入口处理。",
              "Qt 通道详情和右键菜单允许本机分页查看当前开关机批次的原重试/失败事件及续跑记录。按项目、任务和授权通道绑定，只读任务库，沿用原业务状态和原因。",
              "Qt 运行概览卡片展示当前项目与任务快照。重新读取任务回执复用工作台只读刷新；现场核对仅由本机操作员确认，独立留存审阅记录，原回执与资源保护继续生效。",
              "总览关注项按项目及批次定位原异常和观测。定位、工具页切换、查看运行配置与日志范围属于本机阅读操作。AI 任务详情展示当前会话的请求及已有执行回执，审批入口关联原确认对象。通道配置复核窗口提交原预览令牌，沿用 channels.editor.* 权限和保存校验。",
              "Qt 任务历史的批次结果文件仅供本机操作员。使用原任务库、项目运行快照和原通道范围定位，浏览不读取正文，打开交给 Windows 文件关联。历史 WiFi 文件保持所选批次归属，不登记为当前尝试或扩大 AI / 远程权限。",
              "Qt 挂测历史的日期和状态筛选、原任务定位与结果目录打开属于本机操作员查阅动作。复用原任务和运行快照校验。Windows 文件夹打开保持人工控制，目录浏览可能包含项目原始日志及敏感数据。",
              "Qt任务历史通过本机只读窗口预筛当前页，并可按通道、级别、关键词查询选定项目的完整任务事件。按匹配记录分页，导出只写用户选定的新TXT。",
              "Qt 项目和设置菜单共用 projects.remote_scope 本机人工控制面。按完整项目 ID 显示新增和撤销，以默认取消确认；后台复核已打开项目身份及原范围后调用 WorkspaceService.set_remote_projects。AI 和平台没有授权编辑入口。",
              "Qt归档日志是本机人工阅读入口。工作区原文、当前项目串口、主执行日志和资源监测文件按页只读。筛选导出沿用现有本机保存方式，不授予 AI 或远程访问。",
              "Qt系统状态面板只读展示工作区响应、日志写入、显示积压、任务日志和现有资源租约。展开与收起只影响显示，不新增业务能力。",
              "Qt DUT 配置与 ONU 注册的「连接配置」仅控制本机表单显示。任务提交回执可收起表单，手动切换只调整布局，不下发命令，也不增加 AI 或远程操作权限。",
              "工作台的全局统计和日志按项目 ID 筛选。侧栏项目、历史和设置复用原有操作及权限。测试模板仅导航到已打开的源项目，设备侧栏读取缓存，显式刷新沿用原资源枚举。",
                "Qt DUT 配置通过 dut.editor.* 仅向本机 GUI 提供查询、预览和执行。保留确认、版本、网卡、查询绑定和安全停止。私有字段只供本机回填，任务结果和日志隐藏密码。SSID 递增位置由共享服务识别，多个候选由本机操作员选择，dut.editor.preview 校验并冻结逐台名称。WiFi双频/60秒等待、语音线路/编码顺序、TR069能力过滤和手动Inform均沿用原服务。真实设备验收另列。",
                "Qt 2.4G、5G WiFi 按实际 SSID 索引、协议、带宽和信道联动，双频合一分别校验两个频段，共同认证和功率必须两边都支持。保留手填直发。dut.editor.preview 与 dut.wifi_2g.configure、dut.wifi_5g.configure 共用按项配置规则，写入前逐台复核，冲突设备不下发。运行值与能力表仅供查询。",
                "Qt 6G WiFi 可手填直接提交。可选查询按已核实的共同 SSID 索引显示类型和开关，联动协议、带宽及信道。dut.editor.preview 与 dut.wifi_6g.configure 共用逐台组合校验，写入前自动核实。",
                "Qt 三个 WiFi 页的「按 DUT 配置信道」先将双频或单频分配应用到页面草稿，底部执行由 dut.editor.preview 合并逐台信道和表单参数。三个频段的 dut.wifi_*.configure 共用 channel_assignments 及受控审批，按最终组合逐台校验。多台统一等待后逐台回读。",
                "Qt 三个 WiFi 页、语音和 TR069 经 dut.editor.preview 冻结本次非空字段，原配置服务按项校验、下发与回读。多台查询仅回填一致项。「清空本页配置」保留本页查询和索引，只清除本机编辑值。",
                "Qt「批量配置语音账号」按 DUT 编号展开独立递增规则和逐台覆盖。dut.editor.preview 校验并冻结逐台字段，dut.editor.execute 复用语音批量服务与确认、资源准入和安全停止。逐台密码由本机操作员填写，确认、日志和回执只显示密码处理方式。该编辑入口为本机人工控制，通用 dut.voice.configure 继续接收共用参数。",
                "Qt样机升级通过firmware.editor.*本机界面控制，任务和执行仍使用firmware.upgrade和原四套引擎。项目升级选项沿用原配置文件和项目版本，编辑凭据仅在本机GUI回填。固件哈希、网卡、安全停止及只读串口观察使用原任务链。缺少程控电源时由Qt本机确认已手动重启；通用能力参数和原远程准入保持。",
                "Qt写样机参数通过parameters.editor.*本机入口，沿用原参数表预检、生成、受控parameters.write任务及停止。表格、目标及项目版本绑定于本机确认；本机选定路径另存和项目凭据保持本地，外部来源的文件输出与写参范围不扩大。DUT 和写参共用当前项目的本机登录草稿，凭据走原写参显式保存，仅本机显示。串口路径沿原回调，使用和升级共用的只读观察逻辑。Telnet仍使用任务文本日志。",
                "Qt ONU 通过onu.editor.*本机入口接入双型号配置、查询、注册、当前PON精确删除及独立保存OLT启动配置。「配置业务 → 模板查询」通过 onu.templates（kind=both）在同一只读会话查询 ONU 类型和 DBA，保留原单类接口。Qt 与 onu.preview 共用 C300/C600 只读查号，按 PON 从起始值避开占用和手填编号，注册复核预览中的编号。C300单台注册的可选离线清理先只读查询，临时确认绑定本次候选接口和SN，执行由原服务复核仍离线及身份后仅重试一次。保存按原双型号策略，权限绑定原操作和整台OLT，任务结果可独立核对。",
                "AI及其余未迁移控制面仍待实施；本表connected表示既有共享后端能力，不表示所有Qt页面已完成。独立Qt原生验证使用scripts/verify_qt_migration.py，原Tk完整基线不能代替该验证。", ""]
    from src.services.workspace_public_tools import PUBLIC_OPERATIONS
    public = ['', '## 全局会话公共操作', '',
              '下表来自原生助手实际分发的接口。电脑清单与指定临时设备的远程访问分别由目标机主开放。', '',
              '| 接口 | 操作 | 必填参数 |', '|---|---|---|']
    for key, (_, title, _, required, _) in PUBLIC_OPERATIONS.items():
        public.append(f"| {key} | {title} | {'、'.join(required) or '无'} |")
    return "\n".join(lines + public + conversation_matrix(catalog) + [''])


def check(root):
    manifest = root / "scripts/capability_gui_actions.json"
    errors = []
    actions = gui_actions(root)
    if not manifest.is_file() or json.loads(manifest.read_text(encoding="utf-8")) != actions:
        errors.append("GUI动作发生变化，须审查业务覆盖并更新capability_gui_actions.json")
    original_path = sys.path[:]
    sys.path.insert(0, str(root))
    try:
        from src.services.capability_catalog import business_catalog
        catalog = business_catalog()
        expected = render_matrix(catalog, actions)
    finally:
        sys.path[:] = original_path
    ids = [r["feature_id"] for r in catalog]
    if len(set(ids)) != len(ids):
        errors.append("业务功能ID重复")
    functions = {}
    for row in catalog:
        filename = row.get('gui_file', 'line_check_assistant/app.py')
        if filename not in functions:
            path = root / filename
            tree = ast.parse(path.read_text(encoding='utf-8-sig')) if path.is_file() else ast.Module(body=[], type_ignores=[])
            functions[filename] = {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
        if row['gui_entry'] not in functions[filename]:
            errors.append('业务入口不存在：' + filename + ':' + row['gui_entry'])
    errors.extend('专项测试入口不存在：' + name for r in catalog for name in r['tests'] if not (root / 'tests' / name).is_file())
    matrix = root.parent / "CAPABILITY_COVERAGE.md"
    if not matrix.is_file() or matrix.read_text(encoding="utf-8") != expected:
        errors.append("可读覆盖矩阵与机器清单不一致")
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--update", action="store_true")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    if args.update:
        sys.path.insert(0, str(root))
        from src.services.capability_catalog import business_catalog
        actions = gui_actions(root)
        (root / "scripts/capability_gui_actions.json").write_text(json.dumps(actions, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (root.parent / "CAPABILITY_COVERAGE.md").write_text(render_matrix(business_catalog(), actions), encoding="utf-8")
    errors = check(root)
    print("\n".join(errors) if errors else "CAPABILITY_COVERAGE_OK")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
