# 第二轮专项修复与验收交付

日期：2026-11-25。未执行真实云端创建、销毁、续期；未升级依赖、提交Git或开发Docker/SWR。

## 备份与基线

- 当前目录不是Git仓库，因此无Git diff/commit；使用ZIP逐文件差异核对。
- 新备份：`D:/agentsphere/AgentSphere-Lab-backups/batch_engine_v2_20261125_164458.zip`。
- SHA256：`d0244fe504fe81213d0dd379cb697ec13e3268ca838b9a30501992a4b6004d60`。
- 58个项目源码/静态文件/测试/文档等文件，testzip通过且逐文件与备份时原文件一致；校验JSON在备份目录。该独立代码备份不包含虚拟环境与results，不宣称是全部环境镜像。旧备份保留。
- 修改前107/107通过（batch_v2_baseline.log）；修改后129/129通过，失败0、错误0、跳过0（batch_v2_regression.log与batch_v2_test_summary.json）。

## 修改范围与原因

| 文件 | 修改 |
|---|---|
| core.py | 统一任务预检与环境记录；整批测量后清理；应用池适配；未知创建状态；单调间隔防提前返回；历史缺字段兼容；CSV总体P99 |
| batch_async.py | 原生异步三种诊断；健康语义一致；屏障/取消/协程排空；集中清理与应急收尾；资源状态 |
| batch_common.py（新增） | 共享命令校验、健康总时限、批次证据；同步引擎自有异步健康连接桥接 |
| static/index.html、app.js、styles.css | 应用HTTP策略准确标注；解除已实现异步诊断限制；非法组合校验；P99历史展示；窄窗口；修正旧的TTI文字错误 |
| tests/test_batch_v2.py（新增） | 双引擎集成、身份隔离、取消、未知创建、精确计时、P99及导出、3×5证据 |
| tests/test_local_http_v2.py（新增） | localhost真实HTTP连接复用/重建/超时/关闭 |
| tests/test_batch_engines.py | 原Mock测试不再覆盖上一轮证据；间隔断言严格按配置 |
| tests/test_platform.py | HTTP Fake新增close及新应用池适配，保留既有业务断言 |
| tests/test_wave_burst.py | 统一预检失败时验证零创建、零测量，而非虚构每实例预检失败结果 |
| tests/ui_fixture_v2.py、scripts/verify_batch_ui_v2.mjs、scripts/verify_live_ui_v2.mjs（新增） | 禁止云操作的真实页面Mock夹具、已安装Chrome/CDP验收及8765实际服务检查 |

## 批次隔离实证

证据文件：batch_isolation_evidence_v2.json。两引擎均3轮×5台，Fake SDK可控快慢命令，间隔配置12ms；时间为perf_counter单调秒。当前批次所有测量/目标核验结束后才开始正常清理。清理后才计间隔，不提前补位。最后一批next_batch_started=null。

| 引擎 | 创建请求数 | 相邻批次清理后间隔/ms | 每批创建发起偏差/ms |
|---|---:|---|---|
| async_io | 15 | [13.6822, 27.0568] | [0.4018, 0.8099, 1.0623] |
| thread_pool | 15 | [16.2252, 23.7737] | [0.4781, 0.5841, 1.0345] |

上述只证明客户端调用与清理无跨批重叠，不证明服务端实际并发。测试发现Windows Event.wait可能早于请求时长返回，已改为单调截止时刻循环，不放宽断言。

## 异常、取消、指标证据

- 创建超时无ID：UNKNOWN_RESOURCE_STATE、create_success=null，记录pending_resource_rounds，不再次create。执行失败记录与资源是否存在严格分开。
- 命令超时、健康失败、破裂屏障、清理失败覆盖；清理失败阻止后续批次；已创建资源均按销毁策略处理。
- 用户取消覆盖创建/命令/健康/清理、批次间隔和创建前。外层async Task.cancel在创建/命令/健康/清理四处注入，验证已创建ID与清理ID一致、客户端关闭、无剩余任务。
- wave_burst恢复成功仍保留首次失败、无首次TTI值；parallel_delay记录真实等待且不小于配置。
- P99=排序后ceil(n×0.99)-1，整体从全部有效原始值计算；P95同算法但保留至少20样本的历史规则。空/单/重复/10/100/1000/极端尾部/失败超时混合均覆盖。
- 缺完整原始值显示N/A，并统计missing_valid_samples；不从旧应用tti_ms伪造Sandbox TTI。CSV增加overall_p99_ms、p99_algorithm、p99_valid_samples；已有字段保留。
- 源码证据详见ENGINE_PARITY_AUDIT.md及SDK_CONNECTION_POOL_AUDIT.md。

## 真实页面验收

- CUA执行器失败：CreateProcessWithLogonW failed:1920；node_repl初始化也退出。错误来自执行器进程启动，不是页面JS；未改注册表、安全策略或目录权限。
- 替代方案：已安装Chrome无头模式、临时独立用户目录、内置CDP。不是HTML静态推断，也未安装浏览器/依赖。
- Mock本地服务13项检查通过：五卡片等宽等距/P99位置和样本结果、配置顺序、串行固定1、3×5=15、默认间隔2、引擎与连接池范围、51非法、历史报告、取消状态、非法诊断组合阻止提交。
- 用户释放8765后，启动当前server.py并通过8项真实页面检查，保持未连接云端；没有查询真实模板。
- 截图：batch_ui_desktop_v2.png、batch_ui_narrow_v2.png（Mock数据）；batch_ui_live_desktop_v2.png、batch_ui_live_narrow_v2.png（8765实际服务）。窗口宽1440/800，已视觉检查风格、布局及文案。
- 证据：browser_acceptance_v2.json、browser_live_acceptance_v2.json。Mock任务取消验证前端与真实本地API交互，不是云端资源销毁证明。

## 未完成与运行边界

- 云端双引擎结果、限流/路由根因、真实SDK流复用与取消后服务端状态均未验证，不能据本次Mock测试判定平台故障。
- SDK内部池仍SDK-managed；没有安全逐Job重建控制或可靠池等待时长，记录unavailable。未实现应用WebSocket池。
- 未提供正式基准保留模式或自动续期；默认TTL180和批次后销毁不变。
- 没有确认可按唯一创建请求标识精确查回未知资源的AgentSphere接口；需用户/平台依据时间、请求ID、账号区域核实，不自动批量删除。
- 突然进程终止无法保证finally运行；SDK不返回或服务端销毁响应丢失仍需人工核实。
- 两种SDK底层缓存分离、同步/异步清理并行度不同，Batch Duration不能解读为纯平台启动性能。
- 新批次成功率仍以实际已记录实例为分母；取消未提交部分不伪造失败样本。

## 历史保护与下一阶段

batch_v2_change_audit.json记录已变更文件；上一轮时间戳证据逐字节一致；results目录没有备份时刻之后修改的文件；五个第三方包RECORD一致。独立probe、server.py、配置及依赖声明均未修改。

云端联调前：确认无其他任务、目标当前Ready及build未切换、账号/区域/配额和费用授权、代理条件一致，正常重启服务加载最终Python改动。先各引擎1轮×2台、相同连接策略检查首次统计/清理，确认后再3轮×5台；具体创建数量仍需用户另行授权。SDK池冷暖可能影响对照，应交换运行顺序并保留完整原始时戳。不要将此建议视为已执行。

回滚：所有任务结束后正常退出服务；在外部临时目录解压本轮代码ZIP，核对SHA256和文件清单后恢复所需原文件；保留results与现有环境，不覆盖新旧历史结果。新增模块可保留不导入或另行移走。原版107项测试应通过。

## 最终服务状态

已通过正常Ctrl+C结束本轮早先启动的服务，再以最终代码启动8765（PID37760），随后重新通过实际服务8项浏览器检查。当前未连接云端，未运行真实TTI。页面工具错误原文保存在browser_executor_failure_v2.json。用户可打开http://127.0.0.1:8765/；正常进行云端测试前仍须核实授权与前置条件。
