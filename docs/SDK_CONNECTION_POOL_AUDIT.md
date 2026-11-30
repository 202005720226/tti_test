# 已安装 SDK 连接池审计

日期：2026-11-25。主要证据为本机 `.venv-new/Lib/site-packages`，没有修改第三方源码或升级依赖。

## 版本与完整性

Python3.13.5；e2b2.42.0；agentsphere-e2b-patch0.2.0；connectrpc0.11.1；httpx0.28.1；pyqwest0.9.0。

按各发行包 RECORD 的 SHA256 检查：e2b252、Patch9、connectrpc44、httpx31、pyqwest24个文件，均无哈希不一致。详见 sdk_distribution_integrity_v2.json。该检查证明与本地发行包清单一致，不独立证明服务端实现。

## 分层控制能力

| 调用层 | 协议/客户端 | 生命周期及共享 | 可控制范围 |
|---|---|---|---|
| Sandbox/AsyncSandbox.create | 生成的REST API → ApiClient/AsyncApiClient → pyqwest/reqwest | 每次创建外层wrapper，同步/异步分别使用进程级transport缓存；按host池化 | SDK-managed；高层create接口未提供安全的逐Job共享客户端注入/池销毁参数 |
| commands.run | envd ConnectRPC JSON streaming → pyqwest；TLS ALPN决定HTTP版本，支持HTTP/2 | 每实例命令/RPC wrapper，底层取相应同步/异步共享pool；header/codec逐请求 | SDK-managed；不修改HTTP/2、自动重试或认证 |
| kill/set_timeout等生命周期API | REST API，与对应引擎create使用同类transport缓存 | wrapper短生命周期、pool进程级 | SDK-managed；不会为了单Job重建而关闭其他Job正在用的pool |
| 应用/healthz | 项目自有httpx.AsyncClient；当前默认HTTP/1.1 | 新策略每Job一个，或每批一个；Thread Pool通过自有loop线程使用相同实现 | max_connections及max_keepalive_connections=配置并发；keepalive30秒；pool/connect/read/write阶段超时=该请求预算，并额外总时限 |
| 实际build核验 | 项目独立httpx Client/AsyncClient，GET管理API | 单次上下文，结束关闭 | timeout30秒；不受应用HTTP池策略控制 |
| 应用WebSocket | 当前测量没有此协议调用 | 无WebSocket会话池 | 未实现，不冒充HTTP/2池 |

## 本地准确源码依据（相对于 site-packages）

- e2b/sandbox_sync/main.py:165 与 sandbox_async/main.py:169：两种create入口；同步kill504、异步kill509。
- e2b/sandbox_sync/sandbox_api.py:242、sandbox_async/sandbox_api.py:243：get_api_client后POST；同步139、异步140：kill获取相同类型API客户端。
- e2b/api/client_sync/__init__.py:23 与 client_async/__init__.py:23：get_api_client。两文件27–40 connect-only retry；43起缓存键为(proxy, idle read bound, http2)；同步67起与异步68起为各自独立缓存；约70–150构造transport与adapter。
- e2b/api/client_async/__init__.py:129起：adapter关闭不关闭共享pool；get_transport选择HTTP版本与stream读取边界。
- e2b/api/__init__.py:77：默认连接建立重试3次。79–86：keepalive默认300秒、每host空闲20；明确E2B_MAX_CONNECTIONS在该版本不再控制reqwest并发连接数。
- e2b/envd/client_async/__init__.py:64–97：RPC client复用对应SDK pool，PlainHTTPErrorTransport仅做协议错误标准化；stream关闭会取消流。sandbox_async/commands/command.py:284、340：_start以及异常时aclose。
- agentsphere_e2b_patch/_hook.py:27起监视同步/异步类；101起_inject把traffic token写入该ConnectionConfig的extra headers；117起包装__init__。没有添加统一全局鉴权头或改写pool策略。

环境变量可在导入前配置部分SDK空闲池参数，但不是逐Job参数，运行中改变可能影响其他任务。因此不在UI暴露SDK池重建或伪装最大连接限制。底层pool等待没有本项目可可靠采集的稳定接口，记录unavailable，不记虚假0。

## 认证与网络实证

逐实例的沙箱ID、envd token、traffic token仍独立构造请求头，不修改共享client默认headers。原有安装SDK/Patch隔离测试加上双引擎Fake实例逐请求检查、localhost真实HTTP header和peer port检查共同提供离线依据，不能代替云端网关路由验证。

系统代理存在：http/https/ftp均启用；环境变量可为空但httpx trust_env仍可能读取系统代理。最初本地复用断言在系统代理路径下失败，改为本地网络测试显式trust_env=False后严格复用/重建断言通过。生产路径仍保留trust_env默认行为，未关闭用户代理；因此真实实验必须记录代理状态，代理可能改变TCP复用。没有输出代理地址、用户名或认证数据。

## 官方参考与版本边界

[E2B官方Python README](https://github.com/e2b-dev/E2B/blob/main/packages/python-sdk/README.md)提供同步/异步入口说明；2026-11-25读取到main的连接上限描述与本机2.42.0源码不一致，因此本交付不把main能力倒推给本机版本。尝试读取v2.42.0路径未成功，版本化网页未确认；本机安装源码和RECORD是本次能力判断依据。

[Kuasar指定基准文件](https://github.com/kuasar-io/kuasar/blob/c2f581fbef971a9fddfe496d67e0cc9b53d8b859/tests/benchmark/Benchmark.md)延用上一轮已记录的commit；本轮在线重取失败，未据此新增任何WebSocket要求。上一轮文档已指出该文件讨论CRI启动/内存，而不是应用WebSocket池规范。
