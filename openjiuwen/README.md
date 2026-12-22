# agentarts-instrumentation-openjiuwen

OpenJiuwen 语义包：向华为云 AgentArts（agent-ops）上报 openjiuwen / jiuwenswarm 智能体的 Trace 数据。

- 注册 `agentarts` 投影派生：openjiuwen 数据契约（`openjiuwen.*` 属性、span 命名形态）→ AgentArts `gen_ai.*` 平台语义（span.kind 派生、token/输入跨 span 聚合、AGENT 根状态升级、技能识别、显示名压缩等，详见
  [docs/agentarts-semantics.md](https://github.com/huaweicloud/agentarts-instrumentation-python/blob/openjiuwen/openjiuwen/docs/agentarts-semantics.md)）
- 提供 openjiuwen 宿主注入：包装 `init_observability(..., span_exporter_override=...)`，宿主原生导出已指向 AgentArts 网关时自动让位（防重复上报）
- 默认投影只读取 openjiuwen 的属性数据契约。可选的 AgentSight 增强在宿主初始化观测时导入 Jiuwen 工具接口。
- 投影只作用于**导出副本**：不改宿主 span，本地轨迹库等消费者不受影响

## 安装

`agentarts-instrumentation-openjiuwen` 是**自包含发行包**：wheel 内已内嵌 `agentarts-instrumentation-core` 的全部模块（对其无 pip 依赖），安装这一个包即可，无需再装其他 SDK 包。

```bash
pip install agentarts-instrumentation-openjiuwen

# 需要钉死版本时：
pip install agentarts-instrumentation-openjiuwen==0.1.1
```

也可以从 [GitHub Releases](https://github.com/huaweicloud/agentarts-instrumentation-python/releases) 下载自包含 wheel 直装。

gRPC exporter（`opentelemetry-exporter-otlp-proto-grpc`）已作为**必装依赖**随包安装：
AgentArts 接入网关只暴露 gRPC 通道（HTTP 返回 404）。

## 快速开始

方式一（显式集成）：把 exporter 交给宿主的初始化钩子。

```python
import agentarts_instrumentation.openjiuwen  # 注册 agentarts 语义派生
from agentarts_instrumentation import ExporterConfig, Projection, build_exporter

exporter = build_exporter(
    ExporterConfig(
        endpoint="https://apm-access.cn-southwest-2.myhuaweicloud.com",
        protocol="grpc",
        headers={"authentication": "<access_token>"},
        projection=Projection(
            preset="agentarts",
            service_name="AgentArts.<agent_id>.default",   # 平台要求的服务名
        ),
    )
)

# openjiuwen 宿主初始化时注入
init_observability(config, span_exporter_override=exporter)
```

方式二（一键注入）：安装后执行 `agentarts-instrumentation-inject`，向当前 venv 的 site-packages 写入 `.pth`，此后每个解释器进程自动完成注入；执行 `agentarts-instrumentation-uninject` 撤销。

```bash
agentarts-instrumentation-inject
```

> 两种形态的完整步骤、凭证配置与无数据排障，见
> [SDK 形态使用指南](https://github.com/huaweicloud/agentarts-instrumentation-python/blob/openjiuwen/openjiuwen/docs/guide-sdk.md) 与
> [探针式安装器使用指南](https://github.com/huaweicloud/agentarts-instrumentation-python/blob/openjiuwen/openjiuwen/docs/guide-probe.md)。

## 可选的 AgentSight 工具增强

本分支的 `AgentSightSpanProcessor` 复用 Jiuwen 已采样的正式工具 span。它把 trace ID、
span ID 和当前执行上下文传给本机 marker。文件和进程证据由独立的 AgentSight 采集库获取，
由采集宿主上报。增强默认关闭，保留 Jiuwen 原有 exporter，无需修改 agent-core 源码。

使用本分支构建的 SDK 和配套的 **marker ABI 2**。不要将新版 marker 单独替换到旧的
bind/unbind 插桩中。使用上面的一键注入方式时，启动业务进程前设置环境变量或写入
`agentarts_env_file` 指定的文件。

```sh
export agentsight_tool_enhancement_enabled=true
export agentsight_marker_library=/opt/agentsight/lib/libagentsight_tool_marker.so
```

宿主必须启用 Jiuwen 观测，并在调用工具前完成 `init_observability`。工具实例可以提前创建。
探针安装时扫描一次 Python GC 跟踪的对象，为已有的 Jiuwen `Tool` 实例补充包装；
此后创建的工具由工厂直接包装。扫描不在每次调用时执行，初始化耗时随进程对象数量变化。
已开始的调用、初始化前缓存的旧方法引用不会被追溯增强。独立启用增强
无需 AgentArts 云端凭证。关闭 APM 导出不会关闭本地增强。路径须为绝对路径，加载失败、
ABI 不符或初始化失败时不建立增强关联，原业务仍按宿主配置运行。
也可以跳过自动注入，在宿主已有的初始化调用中追加处理器。

```python
from agentarts_instrumentation.openjiuwen.agentsight import AgentSightSpanProcessor
from openjiuwen.extensions.observability.setup import init_observability

processor = AgentSightSpanProcessor("/opt/agentsight/lib/libagentsight_tool_marker.so")
init_observability(config, additional_span_processors=(processor,))
```

### Worker 资源信息

自动注入使用与 AgentArts 主链路相同的 `agent_resource_id` 和 `resource_type`。环境变量优先，
其次读取 `agentarts_env_file` 指向的文件，未指定文件时读取 `~/.jiuwenswarm/config/.env`。
手动注册默认也读取这套配置。手动传入 `resource_id=` 或 `resource_type=` 时使用显式参数组合，
未提供 ID 则留空，未提供类型则使用 `agent`。示例配置如下。

```sh
export agent_resource_id=worker-example
export resource_type=agent
```

每个 Worker 在初始化时固定一组值，变更后需重启 Worker。处理器在每次已采样工具绑定前调用
marker ABI 2 的可选入口 `agentsight_tool_resource`，仅传这两个 UTF-8 字符串，不传凭证。
ID 和类型上限分别为 255 和 63 字节，含 NUL、编码非法或超长的字段单独省略，不截断。
旧版 ABI 2 marker 缺少该入口时，工具仍可关联，采集端两个字段均为空。
配套的采集库 ABI 5 在事件公共字段交付资源信息，ICAgent 需使用新头文件重新编译。

每个进程注册一次，随 Jiuwen 观测关闭。启用时 SDK 在进程内包装 Jiuwen 的工具创建、
`asyncio.Handle._run` 和 `BaseEventLoop.run_in_executor`，在任务恢复、让出及
`asyncio.to_thread` 的执行边界切换关联。显式提交的 `Context.run` 使用指定上下文。
已结束的工具不会被复制的上下文或排队中的任务重新激活。

Jiuwen 文件工具使用的 `aiofiles` 默认不复制上下文。探针对 `aiofiles.threadpool`、
`aiofiles.threadpool.utils` 和 `aiofiles.base` 直接提交到标准 `ThreadPoolExecutor`
的任务单独传递工具标记，覆盖打开、读写及退出时的缓冲写入。支持默认和显式指定的
标准线程池，其他执行器及线程池子类保持原调用方式。
执行结束后清除标记，不复制业务的 `ContextVar`。普通 `run_in_executor` 调用未显式
传递上下文时仍不关联。该识别依赖直接调用方，在 `aiofiles` 升级或增加调度包装后
需复测。无法识别时按普通线程池调用处理。

适用范围为标准 asyncio 默认调度，未覆盖 uvloop、eager 任务或任意同步
`Context.run`。Python 层的私有调度
接口随版本可能变化，升级解释器时仍需验证。采集端不再依赖 CPython 私有 ELF 符号或
Build ID。应当先确认采集端 `target_state=3`、`adaptation_method=3`，再发起工具调用。

## 访问凭证

通过环境变量提供（探针形态还支持 env 文件：默认读宿主自己的 `~/.jiuwenswarm/config/.env`，或用 `agentarts_env_file` 指向独立文件；引号写法与 python-dotenv 统一；**变量名不区分大小写**；进程环境优先）：

| 变量 | 说明 |
|---|---|
| `agentarts_agentops_apm_token` | 接入 token（必需） |
| `agent_resource_id` | 智能体资源 ID（必需） |
| `agentarts_agent_name` | 调用链详情展示名（可选，写入 `gen_ai.agent.name`；不设时等于 `agent_resource_id`） |
| `agentarts_agentops_apm_exporter_endpoint` | 接入网关（可选，默认 cn-southwest-2） |
| `agentarts_agentops_otel_agent_apm_enable` | 显式 `false/0/off` 关闭上报 |
| `agentarts_agentops_aom_exporter_endpoint` | 指标接入地址（可选；与下面各项配齐才启用指标上报） |
| `agentarts_agentops_aom_access_code` | 指标上报鉴权码（接入信息里的 `aom_access_code`） |
| `agentarts_agentops_aom_prometheus_id` | Prometheus 实例 ID（接入信息里的 `aom_prom_id`） |
| `agentarts_project_id` | 华为云项目 ID（指标 header `projectid` 用） |
| `agentarts_agentops_otel_agent_aom_enable` | 显式 `false/0/off` 关闭指标上报 |
| `agentarts_deploy_env` / `agentarts_namespace` / `agentarts_app_name` | 指标必填 label `env` / `namespace` / `app_name`（缺任一不开指标） |
| `agentarts_region` / `agentarts_agent_version` / `agentarts_tenant_id` | 指标可选 label `region` / `agent_version` / `tenant_id`（不设则不带） |

> 指标凭证的变量名与 DSH 探针的接入键名一致；凭证四项 + 必填 label 三项配齐才启用指标，
> 缺一或未配则只上报 trace（stderr 提示缺项）。

## 指标上报

探针在 trace 导出链路上顺带上报指标（不新增埋点、不新增宿主 patch）：7 个指标全部是时间窗口
Gauge（每个采集周期 60 秒一个值），经私有 `MeterProvider` + OTLP gRPC 发到 AOM（与 trace 的
APM 通道相互独立）。指标、label 与计数口径见
[语义映射规范 §4.3.10](https://github.com/huaweicloud/agentarts-instrumentation-python/blob/openjiuwen/openjiuwen/docs/agentarts-semantics.md)。

## 环境要求

- Python >= 3.10
- 依赖：`opentelemetry-sdk`、`pydantic`、HTTP/gRPC 两种 OTLP exporter（均已随包安装）

## 文档

- [SDK 形态使用指南](https://github.com/huaweicloud/agentarts-instrumentation-python/blob/openjiuwen/openjiuwen/docs/guide-sdk.md)（显式集成）
- [探针式安装器使用指南](https://github.com/huaweicloud/agentarts-instrumentation-python/blob/openjiuwen/openjiuwen/docs/guide-probe.md)（.pth 注入；含机制与宿主兼容性实测）
- [设计文档](https://github.com/huaweicloud/agentarts-instrumentation-python/blob/openjiuwen/openjiuwen/docs/design.md)（架构与组件；§4.5 缓冲）
- [AgentArts 语义映射规范](https://github.com/huaweicloud/agentarts-instrumentation-python/blob/openjiuwen/openjiuwen/docs/agentarts-semantics.md)（§4.3 agentarts 派生与裁剪规则）

## 开发与测试

```bash
uv run pytest openjiuwen/tests                 # 单元组（默认全跑）
uv run pytest openjiuwen/tests/integration     # 需本地 agent-core checkout（AGENT_CORE_DIR）
uv run pytest openjiuwen/tests/live            # 需真实平台凭证
```

## License

Apache-2.0
