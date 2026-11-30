# 独立 SDK 复现交付与执行状态

状态：开发及离线验证完成；真实云端两组实验尚未执行。

历史备份已复核：AgentSphere-Lab_20261117_104040_BEFORE_CODE_FIX.zip，SHA256 78b80ecea0cbb3a2d4e266ad3d780520cf9744ce24e550bb5308a638ac35dccb。
本次修改前源码/配置备份：D:\agentsphere\AgentSphere-Lab-backups\AgentSphere-Lab_20261117_145523_BEFORE_ISOLATED_PROBE.zip
SHA256：f601c0097e55b28b0388b9a620bc9fb5b5c10407e8b6008869e64083fbde97dd
35 个原有文件，ZIP CRC 和逐文件哈希验证通过，清单在同名 JSON。未更改旧归档。

新增 scripts/isolated_sdk_probe.py、tests/test_isolated_sdk_probe.py 及本文档。原有源码/配置与本次备份逐文件相同。无 core/server/run/前端/依赖修改。默认执行 FakeSDK，不导入任何业务模块。

独立调用：Sandbox.create → 唯一 printf marker → commands.run（node、/home/node、HOME=/home/node）→ 实际 build 只读核验 → finally kill。无应用重试、sleep、create 后屏障、healthz。build 核验使用已安装 httpx，不改变 SDK transport。create 失败无 ID 时记录 unknown_create_outcome，停止补充；已知实例仍清理。清理/认证/配额/目标异常停止补充，已提交 worker 排空。

SDK 证据：e2b/sandbox_sync/main.py:165、1099；commands/command.py:244、286；sandbox_sync/main.py:504；api/client_sync/__init__.py:26 的 ConnectionRetryTransport 仅重试 ConnectionError。实际连接重试数记录在元数据。Patch 通过 agentsphere_e2b_patch.pth 启动加载，脚本亦显式导入并核验标志。SDK、Commands 和流每实例独立，底层 SDK 池仍按原实现进程共享；未改变协议/重试/池。

离线：新增 13 项测试通过，包括 Fake 10 worker 同时进入命令与 10 路区间重叠、唯一身份、错误映射、清理、精确 stdout、单次调用及报告一致性。两次默认离线 CLI 分别模拟 4/4 和 20/20；结果严格标注 OFFLINE_SIMULATED，不是云端成功率。瞬时 Fake 的两个 CLI 实测重叠均为 1，不声称配置 10 就发生 10 路同时请求。

运行命令（在项目根目录）：

    .venv-new\Scripts\python.exe -B scripts/isolated_sdk_probe.py --concurrency 4 --runs 4
    .venv-new\Scripts\python.exe -B scripts/isolated_sdk_probe.py --concurrency 10 --runs 20

真实运行须具备 E2B_API_KEY、E2B_SANDBOX_URL（安全环境配置），可选 E2B_API_URL。必须先确认其他任务空闲、配额和费用。只准按顺序执行以下两组各一次，合计最多 24；脚本本身不是跨进程配额管理器，不可自行重复执行：

    .venv-new\Scripts\python.exe -B scripts/isolated_sdk_probe.py --concurrency 4 --runs 4 --execute-cloud --confirmed-idle-quota-cost
    .venv-new\Scripts\python.exe -B scripts/isolated_sdk_probe.py --concurrency 10 --runs 20 --execute-cloud --confirmed-idle-quota-cost

第二组必须等第一组目标/清理正常后再运行；任何认证/配额/资源不明问题停止。脚本只接受这两种云端规模组合，预检目标默认 Ready build、CPU、内存。预检不能消除运行中默认快照被外部改变的竞态，因此仍逐实例核验实际 build。

当前阻塞：本进程无 E2B_API_KEY、E2B_SANDBOX_URL，尚未收到认证配置位置和配额/空闲/费用确认；没有发起预检或真实 create。不能声称未复现或已复现。

已有对照报告 tti_6d0bbda1602f475682b948f9e587e2f7.csv 存在，同目标模板/build，20 次中 17 次命令成功。三失败 ID 与用户提供一致，均在 2026-11-17 北京时间 12:18:18 开始对应轮次。该原始数据未修改。

后续解释：独立脚本也失败只说明原业务调度器不是必要条件；全部成功只能说明这一次未复现。独立脚本省去 healthz，结果写盘也占用主调度线程时间，因此与完整基准请求密度及平均 TTI 不严格可比。CSV 保存单调时钟纳秒边界、北京时间及重叠轮次；错误记录脱敏 traceback，不能可靠取得的原始 HTTP 状态/request ID 为 unavailable。仍需服务端关联 ID、时刻、网关路由/upstream 连接日志区分 SDK/Patch/服务端交互。
