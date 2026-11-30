# 受控修复交付（2026-11-17）

## 备份和基线

备份：D:\agentsphere\AgentSphere-Lab-backups\AgentSphere-Lab_20261117_104040_BEFORE_CODE_FIX.zip
SHA256：78b80ecea0cbb3a2d4e266ad3d780520cf9744ce24e550bb5308a638ac35dccb
大小：48,275,525 字节。5,835 个文件，原始文件总大小 97,608,285 字节。
包含隐藏文件、历史结果、.venv、.venv-new、vendor。ZIP CRC、文件数量、每个归档文件与源文件 SHA256 均验证通过；完整清单在同目录 .verification.json。未上传。
用户确认所有任务结束并正常退出后重新检查：未发现项目服务进程或 8765 监听。
无 Git 仓库；本轮以完整备份作为精确基线，不初始化 Git。
Python 3.13.5；e2b 2.42.0；Patch 0.2.0；connectrpc 0.11.1；httpx 0.28.1；pyqwest 0.9.0。未运行启动器、安装或升级依赖。
基线：56/56 通过，19.151 秒。

## 修改

- core.py：增加 create_success、first_command_success、target_build_valid、cleanup_success、overall_success。有效目标 TTI 成功率及分位数仅纳入目标核实成功样本；原始命令事实与原始耗时保留。历史缺少 target_build_valid 的记录沿用原统计兼容分支，不将旧记录假定为已完成新的核验。
- core.py：元数据按 configured/runtime/recovery_policy 分离，记录版本、Python、源码内容哈希、配置、硬件环境、起止时间、当前进程活跃 Job 数、环境代理是否配置及 SDK 显式代理状态。代理布尔值不证明具体请求经过代理。源码哈希覆盖根目录 Python 和 static 文件，不是整个依赖包指纹。
- core.py：记录 parallel_delay 实际诊断等待（包含屏障等待）、worker 通过 Wave 屏障的观测时间和命令发起时间；不将 worker 观测时刻声称为服务端同时开始。
- core.py：从真实 ConnectError 异常链提取 RPC code，HTTP 原始状态、请求 ID、安全响应元数据无法直接取得时固定 unavailable。不以 INTERNAL 推导 500。不添加 transport 拦截、不记录正文或认证头。
- core.py：命令校验成功后再处理取消，取消状态不抹去成功事实；恢复返回后校验单次及总诊断截止时间。
- core.py：新任务结束后补全本任务 CSV 元数据，以临时文件原子替换；保存同任务 metadata JSON；Markdown 和 HTML 展示元数据及原始首次命令成功率。历史文件不修改。
- tests/test_platform.py：原有并行调度 Mock 成功样本明确 target_build_valid=True；不放宽生产判定。
- tests/test_code_fix.py：新增 13 项测试，覆盖目标不匹配、创建/命令/清理失败、取消窗口、恢复迟到、实际延迟、分位数、身份 Token 隔离、错误映射、元数据/多 Job 隔离、历史统计及持久化。

## 验收

最终命令：.venv-new\Scripts\python.exe -B -m unittest discover -s tests -q
69 项通过，0 失败，0 未运行，19.532 秒。基线与最终日志：baseline-code-fix.log、code-fix-tests.log。
中间一次回归失败来自旧 Mock 成功样本没有新的目标核验字段，已补全；另一次发现导入测试类导致重复加载，已移除重复计数。
现有 Wave 正常/异常屏障、恢复成功不污染首次失败、OpenClaw 独立计时和正式计时测试均包含在最终完整运行中。
与备份逐文件比对：原文件只改 core.py、tests/test_platform.py；历史 results、第三方依赖、虚拟环境、vendor 均完全一致；无文件缺失。新增测试、基线/最终日志及本文档。
前端未改；SDK 请求频率、连接池、HTTP/2、自动重试策略不变；没有新增云端请求。正式 TTI 计时定义未改，明确改变的是有效目标统计和取消状态保留。

## 限制与后续

原始 HTTP 状态和服务端请求 ID 仍不可得；未强行网络拦截。异常字段摘要仍表示最近记录的阶段，完整异常链保留在 exceptions/traceback 中。
活跃 Job 数只覆盖本服务进程；未引入跨进程全局配额。全局任务互斥、Session 过期回收、创建响应丢失后的资源核对留待独立修复。
需要平台提供请求关联 ID、真实状态码、upstream 连接失败原因、路由注册和 envd 就绪时间、连接/stream 关联证据。离线测试通过不证明云端根因。
现有 none、Wave、parallel_delay 可以由用户手动验证；parallel_delay 仍是屏障加延迟实验，不等价于创建后独立等待 10 ms。独立 10 ms 等待、连接池隔离及协议固定对照仍需另行修改和离线测试。本轮未执行云端实验。

## 回滚

先等待所有浏览器会话中的任务结束，在服务终端 Ctrl+C 正常退出，核实服务与测试进程退出。
验证 ZIP SHA256 后，解压至新的空目录，按同目录 .verification.json 对全部文件做 SHA256 校验。保留当前目录及新生成实验数据，不将 ZIP 直接覆盖解压到当前目录。确认无进程占用后，将当前目录另存，再将解压目录置于原始 D:\agentsphere\AgentSphere-Lab 路径，避免虚拟环境绝对路径失效。此次备份包含本地环境，不需要为了恢复自动升级或重装。
恢复后先用 .venv-new\Scripts\python.exe -B 核对版本并执行原有离线测试；预期为备份时的 56 项。不要通过会自动安装依赖的启动流程验收。备份及其校验清单应保留在项目外，可能含敏感信息，不上传外部服务。
