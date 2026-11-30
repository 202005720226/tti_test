# 双引擎测量语义对照（第二轮）

日期：2026-11-25。仅离线与本地回环网络验收；未执行云端沙箱操作。

## 共同契约

| 项目 | Thread Pool | Async I/O | 结论 |
|---|---|---|---|
| 目标预检 | work_tti 在任务准备阶段执行一次 chosen_build | 相同入口、进入事件循环之前执行同一次预检 | 一致；失败不提交创建 |
| 环境与版本 | 同入口记录模板规格和五个包版本 | 相同 | 一致 |
| 应用 HTTP 准备 | 主任务在线程启动屏障前创建 ApplicationHTTP | await 测量任务前创建 AsyncClient | 均在单实例计时外；不预连接 |
| SDK 初始化 | Sandbox.create 内 SDK 按需初始化 | AsyncSandbox.create 内初始化 | 初始化/建连/SDK 池等待真实发生在 create 调用内的部分计入 TTI |
| 创建前屏障 | threading.Barrier，线程容量=本批实例数 | asyncio.Barrier，全部 coroutine 已建立后释放 | 一致，无后续批次补位 |
| TTI 起点 | 获得诊断创建锁后、调用 create 前 perf_counter | 相同 | 不计排队/屏障；不扣除调用内网络耗时 |
| TTL、目标、认证 | timeout=180；当前 templateID；settings.sdk_options | 相同 | 不新增云端保留或续期策略 |
| 首条命令 | printf 随机 marker；node、/home/node、HOME | 相同，原生 await | validate_command 共用，退出码0且 stdout 精确匹配 |
| TTI 终点 | 首条正确命令返回且未超过截止时刻 | 相同 | 毫秒保留2位；取消不会改写已返回的成功事实 |
| 应用健康 | httpx.AsyncClient，经线程引擎自有事件循环适配 | 同一 bounded_health_get，在原生循环执行 | HTTP200且JSON对象ok=true；相同路由及逐请求头 |
| 请求时限 | health_request_timeout 与剩余预算取最小；httpx阶段时限+asyncio.wait_for总预算 | 相同共享实现 | 最终响应仍做绝对deadline检查 |
| 健康轮询 | cancel.wait 配置间隔，最多 health_max_attempts | 可取消 await 等待相同间隔和次数 | 未添加新的业务重试；最后一次失败不额外等待 |
| OpenClaw Ready | 与TTI同一起点，首次有效HTTP响应为独立终点 | 相同 | 不用健康响应替代首条命令终点 |
| 实际 build 核验 | 计时后 GET /sandboxes/{id}，独立 Client | 计时后相同路径，独立 AsyncClient | timeout30、X-API-Key，均显式关闭；失败排除有效目标样本 |
| 正常清理 | 全批测量任务及核验结束后集中调用 kill | 全批结束后集中 await kill | request_timeout15；清理失败停止后续批次 |
| 清理执行 | 当前批依序调用同步kill | 同时提交各原生异步kill，全部等待 | 清理执行并行度不同；不影响单实例TTI边界，会影响Batch Duration |
| 批次间隔 | 单调截止时刻循环等待，可取消 | 单调截止时刻循环 await，可取消 | 从完成条件满足之后计时；最后一批不等待 |
| 不确定创建 | UNKNOWN_RESOURCE_STATE，create_success=null | 同 | 无ID不等于资源不存在；不重试、不模糊匹配删除 |
| 指标与报告 | statistics_for / report_* | 共用 | 总体P99来自所有有效原始样本 |

## 诊断模式

parallel_delay、serial_create、wave_burst 都提供原生异步实现，没有 to_thread 回退。parallel_delay/serial_create 沿用既有单批约束（并行且 rounds=1）；wave_burst 沿用 runs=wave_count×concurrency。前后端均拒绝不满足约束的组合。

parallel_delay/serial_create 保留创建后诊断屏障；正式 none 与 wave_burst 不加创建后屏障。创建后延迟只在显式诊断模式出现，并计入该诊断的端到端时长。wave_burst 首次 upstream 失败可在失败后0.2、1秒安排独立探测，总窗口6秒、单次最多2秒；实际返回时刻仍校验截止时间。恢复成功不改写首次失败，不增加有效TTI样本。

## 取消与所有权

用户取消为 Job 事件：不强行丢弃已发出的创建；让SDK在其请求时限内返回，取得ID后对归属当前任务的资源执行既定销毁。屏障、诊断等待、健康轮询、间隔会检查事件。async 外层 Task.cancel 使用 shield 排空正在测量/清理的自有任务，并保证应用客户端退出；测试覆盖创建、命令、健康、清理四个阶段以及当前协程之外无未完成任务。

突然进程崩溃、系统关机、SDK违反其超时契约并永久阻塞，不能由本地finally保证回收。未知创建仅记录轮次、开始时刻、错误诊断及待核实状态；未确认 AgentSphere 提供可用于该请求的唯一创建操作ID，因此没有自动查询/删除猜测资源。

## 必须保留的差异与兼容

- SDK同步/异步各有进程级transport缓存，不能宣称共用同一条连接；池冷暖、线程调度及事件循环开销可不同。
- Thread Pool 的应用HTTP桥接使用一个可关闭的自有事件循环线程；SDK create/command/kill仍在测量worker运行。Async I/O不使用该桥接线程，也未用to_thread包装SDK。
- 老客户端明确提交 sdk_managed 的同步配置仍沿用单请求应用健康客户端；新前端默认 health_job_pool。异步拒绝 sdk_managed，避免没有真实作用的选择。对照实验必须选同一新连接策略。
- 正式测试只支持测量后销毁，不提供保留模式，不能声称已有跨批保留资源隔离验收。独立脚本的retain-failed不受本次修改影响。
- P95 nearest-rank仍要求至少20样本，P99 nearest-rank允许小样本但提示少于100稳定性有限；历史文件没有重写。

## 证据位置

core.py:94 finalize_facts；326 statistics_for；619 tti_round；790 cleanup_sync；803 work_tti。batch_common.py:8 validate_command；17 finish_batch；37 bounded_health_get；41 ApplicationHTTP。batch_async.py:13 run；26 wait_gate；42 recover；63 one；195 cleanup。

测试：test_batch_v2.py、test_local_http_v2.py及原有test_platform.py；精确假时钟下双引擎Sandbox TTI=200ms、OpenClaw Ready=300ms，客户端准备、核验与100秒模拟销毁不进入指标。
