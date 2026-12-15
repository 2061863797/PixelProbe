# MCP 工具与后台任务（2.0）

## 10 个工具

MCP 只有 10 个入口，用参数选择具体能力；每项能力与命令行共用同一个执行函数，
数值结果相同（由 `tests/test_capability_parity.py` 把关）。位置统一写在 `at` 参数里，
写法与命令行 `--at` 相同，见 [地址写法](address.md)。

| 工具 | 选择参数 | 对应能力（命令行） |
|---|---|---|
| `pixelprobe_overview` | `detail=meta/scan/quality` | `info` / `scan` / `workflow --mode quality_overview` |
| `pixelprobe_look` | `view=frame/sheet/xt/yt/reduce` | `frame` / `sheet` / `xt` / `yt` / `reduce` |
| `pixelprobe_measure` | `what=pixel/region/timeline/spectrum/spectrum2d/flow` | 同名命令 |
| `pixelprobe_find` | `query=...`（kind=query）/ `kind=changes/first_change` | `find` / `changes` / `workflow --mode first_change` |
| `pixelprobe_compare` | 不给 / 给出 `reference_path` | `compare` / `workflow --mode compare_media` |
| `pixelprobe_evidence` | `kind=auto/image/streams`（auto 按扩展名） | `evidence` / `streams` |
| `pixelprobe_bundle` | `action=generate/validate/list/read` | `generate` / `validate`；list/read 读取结果包 |
| `pixelprobe_index` | `action=build/show/remove/prune` | `index build/show/remove/prune` |
| `pixelprobe_job` | `action=get/cancel/result` | 后台任务查询、取消、领取 |
| `pixelprobe_system` | `action=capabilities/doctor/cache/storage` | `doctor` / `cache`；能力清单与任务存储维护 |

`pixelprobe_system action=capabilities` 列出全部能力、各自接受的 `at` 写法、计算参数
（`options`）和对应命令行。

### 带刻度的图

`look`、`compare` 默认返回图片；`measure`、`find` 传 `images=true` 时附带对应图片。
图片四周标有原始坐标刻度（切片图的时间轴标帧号），`grid=true` 时叠加 8×6 网格
（A1…H6，与地址里的 `cell(...)` 同一套定义）。图片按 `max_side` 缩放，
`data.images[]` 记录缩放比例和坐标换算，**精确数值请用 measure，不要从预览读取**。

### 结果编号

`find`、`overview(scan)`、`overview(meta)`（已建索引时）返回 `refs`，例如
`event1 → f=14..16`、`anomaly1 → f=15`、`seg3 → f=120..245`。服务器按媒体记住这些编号，
下一次调用可直接写 `at="@event1"`；也可在 `refs` 参数里显式传入名称到地址的映射。

2.1.3 将自动引用限制在本服务进程内。任务与媒体的关联最多保留 4096 条；
编号表最多覆盖 1024 个媒体、合计 65536 个编号，每个媒体最多 2000 个。
容量不足时优先淘汰近期未使用的媒体。编号默认有效 7 天，后台结果中的编号
随原任务到期。已提交任务使用提交时的引用副本。媒体被替换后不能沿用旧编号。
连接到新的服务进程或引用被淘汰后，仍可领取有效结果，确认媒体未变后把结果的
`data.refs` 显式传给下一次调用，例如 `refs={"event1":"f=14..16"}`。

## 后台任务

所有媒体操作都经过同一个有界 FIFO 队列、资源预算、超时与取消。默认 `wait=true`
直接返回结果；长视频或耗时操作传 `wait=false`，立即得到 `job_id`：

1. `pixelprobe_job action=get job_id=...` 查询状态与 `resource_plan`、`resource_usage`；
2. `pixelprobe_job action=cancel` 取消，排队中的任务立即取消，运行中的任务协作退出、超时后强制回收；
3. 状态为 `succeeded` 后，`pixelprobe_job action=result` 领取结果（含全部图片）。

任务状态区分排队、运行、成功、失败、取消、超时和中断；只有原子提交且每张图片的
SHA-256 都核对通过的结果才能领取。服务重启只把未完成的任务标记为 `interrupted`，
不会自动重新执行。

同一任务可多次领取。查询反映提交时的状态，领取时才实际读取并校验结果；
2.1.3 新任务还会核对结果 JSON 的 SHA-256。旧任务沿用原有校验方式。
等待者退出不取消共享的持久任务，如需取消请调用 `action=cancel`。

| 错误码 | 含义与处理 |
|---|---|
| `MCP_JOB_NOT_FOUND` | ID 无效或无记录。检查 ID 与服务使用的结果目录 |
| `MCP_JOB_EXPIRED` | 已超保留期，需重新提交。清理后本进程最多记住近期 4096 个已删除 ID，重启后已删除的记录返回 NOT_FOUND |
| `MCP_JOB_NOT_READY` | 排队或运行中的任务可稍后领取。失败、取消、超时或中断的任务请先查看状态及错误 |
| `MCP_JOB_INVALID` | 任务元数据无效，需重新提交 |
| `MCP_RESULT_INVALID` | 结果文件缺失、格式无效或校验失败，需重新提交 |
| `MCP_STORAGE_UNAVAILABLE` | 存储不可访问，检查权限、磁盘和服务配置后重试 |

2.0 起不再提供 checkpoint 恢复（`resume_job`）：有了媒体索引和执行缓存，重新提交的成本已经很低。
CLI 和 Python API 的 `generate --checkpoint` 不受影响。

## 限制与维护

任务记录默认保留 7 天；正式 Bundle 不随任务记录删除。调用
`pixelprobe_system action=storage` 预览存储占用、过期任务数量与可回收字节；
显式传入 `dry_run=false` 才执行清理。过期依据任务完成时间计算，
不按文件修改时间删除记录。活动任务、正在进行的任务读取或其他存活服务实例存在时，
维护返回 `blocked=true`，可稍后重试。
目录或记录异常时保留相关引用并报告 skipped；未知文件和无法确定归属的目录不删除。

1.x 留下的任务记录与 `.checkpoints/` 目录仍可由该接口按期清理：
仍有保留任务引用的 checkpoint 不会删除；有明确程序归属标记、无任务引用且已过期的
孤立 checkpoint 会被清理；无法确认归属的历史目录保留。
独立 CLI/Python 缓存使用自身的引用保护和 cache inspect/prune，见 [缓存维护](cache-maintenance.md)。

资源预留、配置方式和采样监控边界见 [资源控制](resource-control.md)。
