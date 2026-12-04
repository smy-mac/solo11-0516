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
| `contact recall` | 对药批撤用，无额外字段 |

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
| `reservoir drain` | 对撤用停供格填 `witness,destination,volume`，整格结清到具名弃水账 |
| `reservoir release` | 对已排清的撤用停供格确认解除闭锁，无额外字段 |

同刻混合 `(10,20,40)` 与 `(10,40,0)` 得 `(20,60,40)`。取 5 后带走 `(5,15,10)`。有水格平均龄为 `A/V`，残留为 `M/V`。每分钟 `A` 增 `V`，`M` 减 `k×V` 并在零截断。`low_residual` 或 `high_age` 任一阻断供出。`port_closed`、`wrong_direction`、`wrong_port_use` 和 `cell_isolated` 标明实际连接障碍。`cell_capacity` 表示余容不足。隔离格以专用恢复连接接收，复开时再核两项门槛和正体积。

## 药批撤用

`contact recall` 对具名药批报送撤用，以实账受理顺序生效。按已落账的实投记录认定受影响水团（同一水团多次实投只算一团，确已扣药但当次未满足需氯量的实投同样认定），并按每笔入池、转格、取水、反洗实作发生时的混合比例重放账簿，给出受影响水目前所在的格及份额，以及已带走这部分水的取水和反洗实作号与各自份额。撤用只改变当前可用性：提交时各处的体积、余氯质量和龄矩不变，已办成的入池及其评估凭据原样可查。撤用后正常投药不再扣该批库存（`batch_recalled`），曾用过该批且尚未入池的水团不得凭改道后的合格评估入池（`parcel_recalled`），仍有受影响存量的格全部被扣住普通供出（`recall_locked`，取水、转格和反洗供出同样挡住），与该批无关的格不受影响。旧版写就的账簿重开后即可办理撤用；同一撤用实作重送返回原回执，不重复改变停供状态。

受影响格用 `reservoir drain` 凭单独见证把整格水移到具名弃水账，按原有计量口径一次结清三项余额（`partial_recall_drain` 拒绝部分排放），之后可接收无关水团。日常办理采用值班闭锁：排清并补水后普通供出仍被扣住，直到值班员用 `reservoir release` 单独确认解除（未排清时 `recall_not_drained`）。`show` 的池格投影以 `recall_hold` 给出 `held`（当前是否扣住供出）、`pending_clearance`（是否还欠确认）和已解除的累计份额。撤用联锁不取代原有水质核定和人工关阀、隔离，各项效力并存。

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
