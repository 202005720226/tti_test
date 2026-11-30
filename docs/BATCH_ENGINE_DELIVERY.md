# 批次并发与 P99 实施记录

日期：2026-11-25。无 Git 仓库；没有提交 Git、升级依赖或云端操作。

## 实施范围

修改 core.py、static/index.html、static/app.js、static/styles.css、tests/test_concurrency_limits.py；新增 batch_async.py、tests/test_batch_engines.py。

普通并行由动态补位改为固定批次：每批最多配置并发数，创建前屏障，所有结果及清理结束后才提交下一批。线程数等于并发数。旧 runs 仍表示总实例数，旧请求默认间隔0；新 rounds×concurrency 计算 runs，新请求间隔默认2秒，范围0–3600秒，总数上限仍100。串行为并发1。历史CSV及报告没有改写。

P99 从有效目标、首次命令成功的原始 sandbox_tti_ms 样本按 nearest-rank（ceil(n×0.99)-1）直接计算。无样本为null/页面N/A，少于100提示尾部稳定性有限。P95原有至少20样本规则保留。失败数与超时数分别输出，超时属于失败的一部分，不能相加作为总失败数。

新增round_id、sandbox_index、执行引擎、连接策略、scheduled_at、创建发起/返回、命令/应用Ready和清理时间。批次记录包含实际发起数、成功/失败/超时、P99、开始时间偏差、批次耗时、清理跨度；清理跨度为最早清理开始到最晚成功清理完成，不是各清理耗时之和。池等待时间没有可靠底层接口，标记unavailable。客户端时间偏差不能证明服务端并发。

## 两种引擎与边界

Thread Pool复用原单实例测量函数及诊断功能。Async I/O使用当前AsyncSandbox原生await create/commands.run/kill，无to_thread。正式基准保留相同create到首次正确命令返回口径；健康检查仍为HTTP200且JSON ok=true。实例TTL180秒且finally清理，不提供保留实例模式。异步清理失败的ID记录在residual_sandbox_ids，需要在沙箱管理连接后处理，不把AsyncSandbox对象交给同步手动操作接口。

当前异步引擎仅开放正式基准，历史parallel_delay、serial_create、wave_burst仍要求Thread Pool，提交不支持组合会明确报错。这是实现覆盖限制，不是SDK缺少异步支持；本轮尚未完成异步诊断恢复路径的等价迁移和验收。异步目标预检在任务开始、计时外执行，实际buildID逐实例事后验证；与同步逐实例预检时序不同。

## 连接管理

实际安装 e2b2.42.0、agentsphere-e2b-patch0.2.0、httpx0.28.1；同步和异步Sandbox初始化Patch均已加载。

SDK api/client_async/__init__.py及对应sync模块共享pyqwest transport，缓存键包括代理、读取边界、HTTP版本。api/__init__.py记录keepalive默认300秒、每host空闲20；并明确E2B_MAX_CONNECTIONS不再控制reqwest并发连接。原有SDK仅建连重试保持不变。没有修改site-packages、HTTP/2或认证头。

异步应用健康与实例核验复用任务内httpx.AsyncClient，max_connections/max_keepalive_connections等于任务并发，keepalive30秒；可选每批重建并关闭。选项只控制这些HTTP请求，不控制SDK创建和envd池。每次请求独立传入沙箱路由/认证头，不修改共享默认头。同步健康路径仍沿用原health_get的单请求AsyncClient；因此两引擎连接行为不是完全相同的控制变量。

现有TTI未执行应用WebSocket连接，不新增或宣称WebSocket池。不能复用不同沙箱的WebSocket会话；此项为未实现协议，不是已通过端到端隔离验证。

## 官方参考

Kuasar tests/benchmark/Benchmark.md，文件最近提交 c2f581fbef971a9fddfe496d67e0cc9b53d8b859：
https://github.com/kuasar-io/kuasar/blob/c2f581fbef971a9fddfe496d67e0cc9b53d8b859/tests/benchmark/Benchmark.md
该文档讨论CRI启动时间和内存测试；未找到WebSocket连接池规范。未对整个仓库做穷尽性否定。
E2B官方README：https://github.com/e2b-dev/E2B/blob/main/packages/python-sdk/README.md
实际接口依据本地安装sandbox_async/main.py、sandbox_async/sandbox_api.py、api/client_async/__init__.py以及Patch _hook.py。在线main不等同固定安装版本。

## 测试与未完成验收

修改前102项通过，修改后107项通过。新增测试包含P99空/单/100样本、失败超时分离、3×5总数、固定批次慢任务清理和间隔、原生异步Fake SDK清理统计、本机HTTP/1.1长连接复用与重建关闭及逐请求身份隔离。原有屏障异常、取消、首次失败恢复、清理失败回归保持通过。独立SDK脚本未改。

MOCK证据见batch_isolation_mock_evidence.json：15个创建，下一批相对上一批最后清理间隔约42.135ms和31.883ms，测试配置30ms。该证据非云端数据。新增本地HTTP测试是真实回环网络，但SDK仍由Fake替代，没有云端测试。

浏览器执行器因CreateProcessWithLogonW错误1920不可启动，未完成真实UI截图和交互验收。前端JS语法检查通过。异步异常/取消与每批池重建尚需更多专项集成覆盖；不能将107项通过称为用户所列全部验收点均完成。

备份：D:/agentsphere/AgentSphere-Lab-backups/batch_engine_20261125_162213.zip
SHA256 cc106501e942869041f6da65b9d4961a54ecf1591402b6fede8881e04e287ade

服务可能仍加载旧Python代码；仅在所有任务结束后正常重启。未强制终止现有服务。
