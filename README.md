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

所有写请求用 `--file` 传 UTF-8 JSON。请求共用 `command`、`target`、`at`、`version`。实际动作另加 `action`。ID 用字母、数字、下划线、点、冒号或连字符。`setup` 用 `kind` 和 `data`。`plan` 与 `observe` 用 `entity` 和 `data`，观测另填 `measured`，确认时间 `at` 即收到时间。观测和计划只存证。`show` 以 `--kind`、`--id`、`--start`、`--end` 查询对象及回执。`--at` 进行只读投影，`--concentration` 给出指定浓度下滤量上界。事件序 `seq` 标明同刻顺序。

退出码 `0` 用于成功与已接受的未达标实绩，需读回执 `status` 区分 `success` 和 `accepted_unmet`。退出码 `2` 用于拒绝、身份冲突、审计差异或 CLI 用法错误。退出码 `1` 用于输入文件、存储或场景执行异常。带 `seq` 的拒绝已记账且业务状态已回滚，修正条件后以新命令和新实作身份申报，仍引用原水团、洗次或池格。相同命令或实作的有效负载原样重放返回原回执。存储异常整体回滚后可用原身份重试。查询回执中的 `commands` 列出已收到的命令身份。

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
| `reservoir handover_open` | `items:[{parcel,port\|ports:[...]}]`，开单并立即办理第一轮；`target` 为单号，`version` 为单据版本 |
| `reservoir handover_add` | `items` 同上，向未结同一张单追加具名水团与入口（只改清单，不办理） |
| `reservoir handover_continue` | 仅公共字段；用原单号与新的 `at` 办理下一轮 |
| `reservoir handover_close` | 仅公共字段；结单并解除余下水团的待办归属 |
| `reservoir handover` | 统一入口，另填 `mode=open\|add\|continue\|close` |
| `reservoir transfer` | `destination,port,volume` |
| `reservoir draw` | `port,volume` |
| `reservoir isolate` / `reservoir reopen` | 隔离关闭出水口，复开用 `ports` 指定开启的出水口 |
| `reservoir valve` / `reservoir switch` | `valve` 对端口指定 `open` 及可选 `new_version`。`switch` 对池格指定 `new_version`，确认分钟先按旧版结账 |

同刻混合 `(10,20,40)` 与 `(10,40,0)` 得 `(20,60,40)`。取 5 后带走 `(5,15,10)`。有水格平均龄为 `A/V`，残留为 `M/V`。每分钟 `A` 增 `V`，`M` 减 `k×V` 并在零截断。`low_residual` 或 `high_age` 任一阻断供出。`port_closed`、`wrong_direction`、`wrong_port_use` 和 `cell_isolated` 标明实际连接障碍。`cell_capacity` 表示余容不足。隔离格以专用恢复连接接收，复开时再核两项门槛和正体积。

## 入池交接单（可续办）

`reservoir handover_open` 开一张具名交接单（实体 `handover_order`），清单逐行给出水团 `parcel` 与该团准走的具名入口 `port`（单个）或 `ports`（多个候选）。开单即按请求 `at` 办理第一轮；之后 `reservoir handover_continue` 用同一单号、新的确认分钟报送下一轮；`handover_add` 可向同一张未结单追加水团（只改清单）；`handover_close` 结单。

每轮先在**不改账**的前提下按当时实账投影评估每个待办团的全部候选入口：沿用 `contact.handoff` 的等待衰减与出口余氯（及 CT、需氯、路径）重查，沿用 `ports.connection` 的入口用途/方向/开启/端口时钟与格隔离裁决，再按各格剩余容量做精确的最大总体积多选装箱（水团整团入一格，同格多团共用余容）。同量最优解按 `(水团, 格号, 入口)` 字典序取唯一可重复选法。只有中选水团走与 `reservoir admit` 相同的 `inventory.admit_one` 内核落账：按移交时的 `V,M,A` 写 `parcel:团 → cell:格` 分录与 `admission` 回执，等待衰减分录照常。搜过未中选的尝试不消费水团、不推进任何时钟、不留分录；因余氯/端口/容量等不能入池的团保留待办，并在回执 `pending` 中给出 `blockers` 与投影值。

回执的 `admitted` 列出本轮实入水团、格号、入口、体积、`admission` 记录键与库存余额，`pending` 列出仍待办水团及其评估。一轮内的全部入池、单据待办更新与分录在同一事务事件提交；处理器中途遇到技术故障时整轮回滚，可用原命令/实作身份重试。相同命令或实作的有效负载重放返回原回执，重开账簿后重送第一轮报送不会变成新一轮。

归属与旧入口的固定策略为**交接单独占受理**：任一待办水团已挂在未结交接单上时，旧 `reservoir admit` 一律拒绝 `parcel_handed_over`，拒绝结果带 `order`、`registered_ports` 与接手提示（用单号 `handover_continue` 报新分钟，或 `handover_close` 释放）。同一待办团不能同时挂两张未结单（开单/加团即拒）。结单解除余下水团的归属，此后旧入口恢复原手续；已入池团的 `admission` 与单据条目始终可经 `show --kind handover_order --id 单号` 和 `audit` 追查。未挂单水团的 `reservoir admit` 行为不变，水团无论经哪条入口都只结算一次（每个 `water_parcel` 至多一条 `admission`）。

两格空池 A 容 6、B 容 4；已核定 P=4 可走 A/B，Q=6 只走 A，R=2 只走 A。开单清单给 P 的 `ports=[inA,inB]`、Q/R 为 `[inA]`，第一轮最优为 P→`inB`（B 收 4）、Q→`inA`（A 收 6），合计 10，R 留待办。下一分钟先从 A 的 `tapA` 实取 2 mL（A 余 4），旧入口申请 R 被 `parcel_handed_over` 拒绝，再 `handover_continue` 即在 A 收 R 的 2 mL，终态 A=6、B=4。若 R 在第一轮确认时余氯恰好等于下限而等待衰减为正、下一分钟跌破下限，则续办时 R 以 `low_outlet_residual` 留待办，A 保持取水后的 4 mL；旧核定回执与新腾出的空位都不替代当刻移交核定。完整可运行核对见 `tests/test_handover.py` 与场景 `handover-pqr`：

```sh
work=$(mktemp -d)
python3 -B -m water --db "$work/plant.db" init
python3 -B -m water --db "$work/plant.db" demo --scenario handover-pqr
python3 -B -m unittest tests.test_handover
rm -r "$work"
```

开单请求示例：

```json
{"command":"ho-open-1","action":"ho-round-1","target":"sheet-pqr","at":0,"version":"sheet-v1",
 "items":[{"parcel":"P","ports":["inA","inB"]},{"parcel":"Q","ports":["inA"]},{"parcel":"R","ports":["inA"]}]}
```

续办请求示例（`target` 即单号，`version` 与开单一致，`at` 为新的确认分钟，`command/action` 每次换新身份）：

```json
{"command":"ho-cont-2","action":"ho-round-2","target":"sheet-pqr","at":1,"version":"sheet-v1"}
```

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
