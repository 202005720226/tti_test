# Wave Burst 交付记录

稳定版：D:\agentsphere\AgentSphere-Lab-backups\AgentSphere-Lab_20261116_171152_STABLE_BEFORE_WAVE_BURST.zip

SHA-256：fd53899914db3690026f66b92bbc409bf75a634168e174a112c05af96d99eec1

大小：18,709,312 字节；181 个原始文件。ZIP CRC 和全部清单 SHA-256 校验通过。内部 BACKUP_MANIFEST.json 保存文件清单。原目录和完成目录均无 Git 仓库，未初始化 Git。

扫描核实（原始行号）：core.py:462 为 Access-Token 请求头及 sdk.traffic_access_token 属性引用；tests/test_platform.py:663 为 Mock SDK 的 integration 测试令牌。均为精确核实的误报，其他扫描规则保留。排除虚拟环境、缓存、真实配置和日志。规则扫描不能证明不存在所有未知格式秘密。

修改 core.py：独立 wave_burst 参数校验、单线程池逐波屏障、失败恢复诊断、CSV 追加字段及分波报告；HTML 复用完整转义后的 Markdown 诊断章节。
修改 static/index.html、static/app.js：模式选项、波次数、并发数、总数联动和恢复开关及费用提示。
新增 tests/test_wave_burst.py：8 项 Mock 回归。原 tests/test_platform.py 未改。

全部回归：56 项通过（18.258 秒），详见 offline-regression-full.log；JavaScript node --check 通过。受限环境本机 HTTP 测试连接失败，允许回环访问后全部通过。未调用真实云端接口。原 results 文件逐一与备份 SHA-256 比较，均未变更。

每波复用同一线程池；预检结束后在 create 前同步，等待该波所有任务的 finally 清理结束才提交下一波。预检异常中止屏障，取消轮询中止屏障，屏障最多等待 min(30, ready_timeout) 秒。普通并行仍使用 FIRST_COMPLETED 动态补充。
恢复仅匹配明确 upstream cluster 错误，同一 SDK 实例执行唯一 marker 命令；从首次命令结束约 200/1000 ms 发起，最多两次、单次最多 2 秒、总预算 6 秒。取消打断等待；在途 SDK 调用依赖 SDK 超时，不能强制终止。首次失败不改写，不填写恢复后 TTI。可选独立 HTTP 诊断未启用，字段为 not_tested。

手动实验：启动原有本地平台，连接账户，选择现有 Ready 模板和快照，选择“分波突发并发诊断”。默认每波 8、3 波、总计 24；确认资源费用提示和恢复开关后手动点击开始。下载 CSV、Markdown、HTML 查看首次成功与恢复统计。尚未做真实云端性能验证或浏览器视觉验证。

恢复：停止平台进程，将 ZIP 解压到一个新的空目录；按 BACKUP_MANIFEST.json 核对文件哈希，重建虚拟环境并从安全来源提供本地凭据，再切换启动路径。不要直接覆盖当前目录，以免残留新增文件。备份不含虚拟环境及真实凭据。

正式 none 基准的调度、计时定义和成功率统计保持原有逻辑；原有两种诊断回归通过。此次仅备份、开发和离线验证。
