# 饮水滤池反洗、消毒接触与清水池混合调蓄簿

Python 3.11+ 标准库离线训练项目。所有参数、来源和凭证都是合成数据。输出只表示本模型的账务和判定结果。项目与实际设备或外部服务无连接，禁止用于卫生合规、工程设计或设备操作。

## 启动与验收

```sh
work=$(mktemp -d)
python3 -B -m water --help
python3 -B -m water --db "$work/plant.db" init
python3 -B -m water --db "$work/plant.db" demo --scenario filter-to-tap
python3 -B -m water --db "$work/plant.db" show --kind port
python3 -B -m water --db "$work/plant.db" audit
python3 -B -m unittest
rm -r "$work"
```

`demo --help` 列出全部场景。三个独立业务组分别提供 `filter-normal`、`filter-failure`、`contact-normal`、`contact-failure`、`reservoir-normal`、`reservoir-failure`。联动场景含 `filter-to-tap`、`wash-loop`、`cell-reopen` 及其恢复分支。演示中的业务拒绝是场景的预期结果，场景校验理由码并从正式写入口采集实作回执。相同演示重放返回原回执。

## 命令与重试

所有写请求用 `--file` 传 UTF-8 JSON。请求共用 `command`、`target`、`at`、`version`。实际动作另加 `action`。ID 用字母、数字、下划线、点、冒号或连字符。`setup` 用 `kind` 和 `data`。`plan` 与 `observe` 用 `entity` 和 `data`，观测另填 `measured`，确认时间 `at` 即收到时间。观测和计划只存证。`show` 以 `--kind`、`--id`、`--start`、`--end` 查询对象及回执；加 `--page-size`/`--cursor` 走只查回执的索引快路径（见下文「回执快路径与交班续查」）。`--at` 进行只读投影，`--concentration` 给出指定浓度下滤量上界。事件序 `seq` 标明同刻顺序。

退出码 `0` 用于成功与已接受的未达标实绩，需读回执 `status` 区分 `success` 和 `accepted_unmet`。退出码 `2` 用于拒绝、身份冲突、审计差异或 CLI 用法错误。退出码 `1` 用于输入文件、存储或场景执行异常。带 `seq` 的拒绝已记账且业务状态已回滚，修正条件后以新命令和新实作身份申报，仍引用原水团、洗次或池格。相同命令或实作的有效负载原样重放返回原回执。存储异常整体回滚后可用原身份重试。查询回执中的 `commands` 列出已收到的命令身份。

## 回执快路径与交班续查

交班员持格号、实作号或报送号查一个分钟区间内的回执时，用 `show` 的回执分页快路径；它走 `receipt_index` 本地索引（首次查询自动做一次性、可重复的索引准备，冻结版账簿同样可用；索引只是可重建的投影），只解码当页回执，不枚举业务对象，也不遍历区间内不匹配的事件。命中口径与 `audit.history` 完全一致：`--id` 命中回执 `target`（格号等目标）、`action`（实作号）或 `command` 表中任一报送号；`--start`、`--end` 为含端点的分钟；同一事件多重命中只返回一份；按 `seq` 原事件序排列；成功与业务拒绝回执都返回；每份回执的 `commands` 是该次读取下的完整报送号列表。

```sh
# 第一页：每页 1 条；保存 receipts[0] 与 cursor（续查凭据，纯字符串，可写文件）
python3 -B -m water --db "$work/plant.db" show --id A --start 7 --end 7 --page-size 1
# 关掉程序、甚至换进程后，仅凭凭据续查（不必保留连接或原进程）
python3 -B -m water --db "$work/plant.db" show --cursor '<上一页 cursor>'
```

分页响应字段：`receipts`、`cursor`（末页为 `null`）、`has_more`、`page.page_size/returned`、`status`、`mode`、`query`、`fingerprint`。`status` 有三种：`ok`（本页有回执且还有后续）、`complete`（正常到末页，`cursor=null`）、`restart_required`（默认 `--mode restart` 下，续查时发现本次查询的命中条目或任一报送号相对首页已提交账况发生变化，例如旧动作被人用新报送号重送）。出现 `restart_required` 时本页不返回回执、`cursor=null`，交班应暂停拼接，用同一 `--id/--start/--end` 从第一页重开；重开后的清单按新的 `seq` 序包含迟到进入范围的旧事件（例如补挂了 A 格号的 B 格旧取水会排在两笔 A 取水之前）。冲突或回滚的报送随事务一起消失，不会改变查询结果。

需要让一次交班始终对应首页所见账况时，用 `--mode snapshot`：首页凭据锁定完整命中序号清单和当时的报送号集合，后续页即使有新报送号也仍按原清单交完，后来挂上的报送号留给下一次新查询；该模式下续查只会得到 `ok` 或 `complete`。两种模式都不要求原进程或数据库连接存活，两页之间正常写请求与同内容重送可继续办理。Python 入口为 `water.audit.receipt_page(book, identity=..., start=..., end=..., page_size=..., cursor=..., mode=...)`；不带分页参数的 `show` 与 `audit` 调用和返回格式保持不变。回归见 `tests/test_handover.py`（旧账等价、跨进程续查、迟到报送号前后两份清单、首页条目补号触发重开、快照模式、小账/大账同页与查询计划/解码计数、冻结基线账簿、冲突回滚）。

举例，登记滤池曲线版本的文件内容如下。

```json
{"command":"setup-f1","target":"f1","at":0,"version":"f1","kind":"filter","data":{"H0":2,"a":1,"Hmax":12,"demand":1}}
```

```sh
python3 -B -m water --db "$work/plant.db" filter setup --file curve.json
python3 -B -m water filter backwash --help
```

## 滤池和反洗

| 命令 | 公共字段之外的请求字段 |
|---|---|
| `filter setup` | `filter` 曲线 `H0,a,Hmax,demand`，`wash` 规则 `Srestore,area,Imin,b,continuous,settle`，`filter_cell` 可设 `S`，`washwater_basin` 设 `capacity`，`wash_source` 设 `source,certificate,V,M` |
| `filter run` | `start,end,flow,volume,concentration,parcel`，`version` 为滤层绑定曲线 |
| `filter backwash` | `cycle,start,end,volume,basin`，`source` 或 `cell,port`，可附 `observation`，`version` 为洗次规则 |
| `filter dispose` | 对废水池填 `volume` |
| `filter recover` | 对滤格填 `cycle` 与洗次规则版本 |

捕集质量等于浓度乘体积，水头损失为 `H0+a×S`。曲线 `2,1,12` 从零沉积实滤 10 毫升浓度 1 得 `S=10,H=12`，仍生成 10 毫升水团，滤格随后待洗。反洗强度为实洗量除以时长和面积。面积 2 时，2 分钟用 4 毫升达到强度 1。脱污率 2 时除去 4 微克，废池接纳 4 毫升与 4 微克固体。连续有效时间足 2 分钟且 `S≤6`，距最后流动结束静置 2 分钟可复滤。`head_limit` 附滤量上界，`waste_capacity` 和 `insufficient_water` 附当前实作上限。`weak_wash` 仍计真实耗水及废池占用。`wash_incomplete` 和 `settling` 给出复滤义务。

## 接触

| 命令 | 公共字段之外的请求字段 |
|---|---|
| `contact setup` | `contact` 规则 `waiting,CT,minimum,segments`，每段 `id,volume,k`。`contact_lane` 绑定规则。`chemical_batch` 填 `stock,concentration,expires`。`contact_seed` 填 `source,certificate,V,M,demand` 和 `A` 或 `birth` |
| `contact receive` | 对已登记外来水或在滤池侧的水团填 `lane` |
| `contact dose` | `batch,volume` |
| `contact advance` | `mode=flow` 或 `dwell` 填 `segment,start,end,flow`。`enter` 填 `segment,start`。实际绕行 `bypass` 填 `position` |
| `contact assess` | 对水团核定当前尝试 |
| `contact reroute` | `lane`，可填当前目标 `path_version`，公共版本仍指原尝试 |
| `contact discharge` | `destination` |
| `contact switch` | 对空廊道填 `new_version` |

各段 `[start,end)` 使用显式精确分钟，`end≤at`。流动时长为段有效容积除以流量。驻留要求具名入段证据和零流量，驻留结束后可从同一端点继续流动。廊段以外的间隔只衰减和增龄。10 毫升水的需氯为 10 微克，实投 1 毫升浓度 50 的药液后剩 40 微克。两段各 20 毫升，流量 10、`k=1/2` 时浓度 `4→3→2`，CT 分别 7 和 5，出口质量 20 微克。衰减触零后 CT 停止增长。`batch_expired` 在到期分钟即生效。`demand_unmet` 可由新实投补偿。`unproved_occupancy`、`interval_already_settled`、`wrong_segment` 与 `short_or_long_flow` 拒绝无效接触证据。`observed_bypass` 记实际隔离，回流新开尝试。核定后入格仍检查 `low_outlet_residual`。

## 清水池格和端口

| 命令 | 公共字段之外的请求字段 |
|---|---|
| `reservoir setup` | `reservoir` 规则 `k,minimum,maximum_age`。`reservoir_cell` 填 `capacity`。`reservoir_seed` 填 `source,certificate,V,M,minimum,waiting` 与 `A` 或 `birth` |
| `reservoir setup` 的 `port` 与 `port_version` | `use` 取 `tap,wash,inlet,recovery,transfer,recovery_transfer`，按方向填 `source` 或 `destination` 或两者。初开需 `open` |
| `reservoir admit` | `parcel,port` |
| `reservoir transfer` | `destination,port,volume` |
| `reservoir draw` | `port,volume` |
| `reservoir isolate` / `reservoir reopen` | 隔离关闭出水口，复开用 `ports` 指定开启的出水口 |
| `reservoir valve` / `reservoir switch` | `valve` 对端口指定 `open` 及可选 `new_version`。`switch` 对池格指定 `new_version`，确认分钟先按旧版结账 |

同刻混合 `(10,20,40)` 与 `(10,40,0)` 得 `(20,60,40)`。取 5 后带走 `(5,15,10)`。有水格平均龄为 `A/V`，残留为 `M/V`。每分钟 `A` 增 `V`，`M` 减 `k×V` 并在零截断。`low_residual` 或 `high_age` 任一阻断供出。`port_closed`、`wrong_direction`、`wrong_port_use` 和 `cell_isolated` 标明实际连接障碍。`cell_capacity` 表示余容不足。隔离格以专用恢复连接接收，复开时再核两项门槛和正体积。

## 单位和核对

| 字段 | 单位 |
|---|---|
| `at,start,end,clock,birth,expires,settle,continuous` | 分钟，廊段边界及推导值可为分数，其余操作时间为整数 |
| `V,volume,capacity,stock` | 毫升，输入为整数 |
| `M,S,demand` | 微克，期初及实测质量输入为整数，派生可为分数 |
| `A` | 毫升·分钟 |
| `flow` | 毫升/分钟 |
| `concentration,minimum,residual` | 微克/毫升 |
| `k,waiting` | 微克/(毫升·分钟) |
| `CT` | 微克·分钟/毫升 |
| `area` | 合成平方单位 |
| `Imin,intensity` | 毫升/(分钟·合成平方单位) |

精确量用整数或 `{"n":分子,"d":分母}`，分母为正。空水体的浓度和平均龄为 `null`。`invalid_number` 拒绝布尔、负值、错误单位精度及禁止的零值。`version_mismatch`、`time_reversal`、`duplicate_source` 和 `identity_conflict` 分别标明版本、时序、来源和身份问题。审计展示期初来源、每账户账务余额、处置与供出、药量及有效氯消耗、衰减、各水团当前占用以及回执。池格只核完全混合平均年龄。
