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
| `filter calibrate` | `data.kind=enable` 填 `policy` 与 `H0,a` 的有界区间；`data.kind=reading` 填 `ref,minute,H` 闭合区间 |

捕集质量等于浓度乘体积，水头损失为 `H0+a×S`。曲线 `2,1,12` 从零沉积实滤 10 毫升浓度 1 得 `S=10,H=12`，仍生成 10 毫升水团，滤格随后待洗。反洗强度为实洗量除以时长和面积。面积 2 时，2 分钟用 4 毫升达到强度 1。脱污率 2 时除去 4 微克，废池接纳 4 毫升与 4 微克固体。连续有效时间足 2 分钟且 `S≤6`，距最后流动结束静置 2 分钟可复滤。`head_limit` 附滤量上界，`waste_capacity` 和 `insufficient_water` 附当前实作上限。`weak_wash` 仍计真实耗水及废池占用。`wash_incomplete` 和 `settling` 给出复滤义务。

### 换表期的临时标定

单个滤格可经 `filter calibrate`（非实作命令，无 `action`）显式启用临时标定，登记 `H0` 与正斜率 `a` 的有界初始区间和日常签发口径 `policy`：`joint` 在全部已采信读数仍共同成立的 `(H0,a)` 联合可行域上直接求压差上界；`box` 先取两参数在联合可行域内各自可达的上下界，再用包围盒求保守上界。两种口径都先检验读数能否共同成立，不能用各参数各自有解代替。`Hmax`、产水需氯规则与洗次参数仍取已登记版本，固体账 `S` 只由实际滤程和实洗改变，标定本身不产生任何守恒分录。

读数报送 `data.kind=reading` 须带所引实际滤洗动作 `ref`、测量分钟 `minute` 和闭合压差区间 `H`。约束使用该动作实作结束时账面 `S`，报送人不能填 `S`，也不采用报送当天的 `S`。测量分钟必须严格落在所引动作结束之后、下一次实际滤洗开始之前，允许晚到；迟到读数可收紧后续核定，已生成的水团、滤洗分录和原回执保持原样。每次纳入前检查是否还有同一对 `H0,a` 能同时解释全部已采信读数，矛盾读数以 `conflicting_reading` 拒绝并保留可查回执，重开账簿仍沿用拒绝前的标定证据。窗口违规为 `reading_out_of_window`，重复启用为 `duplicate_entity`，未知口径为 `invalid_policy`。

启用标定后，`filter run` 与 `filter recover` 用当时可证实的压差上界替代固定曲线水头：超限整笔拒绝（`head_limit` 附 `upper_volume`、`head_upper` 和所用证据），不推进滤格时钟也不生成水团；上界恰达 `Hmax` 时滤格转入待洗。复产还要求一条归属本洗次最后一段实洗、且测量分钟不早于该段静置届满时刻的读数，否则 `missing_calibration_reading`；追加实洗后按新的末段重新认定静置时间和读数归属。未启用临时标定的滤格仍按原固定曲线手续滤洗和复产，回执 `evidence` 为 `null`。

例如登记 `H0∈[2,4]`、`a∈[1,2]`，实滤到 `S=1`、`S=2` 后先采信第二次停流 `H=6`，再补报第一次停流 `H=21/4`：后者单看初始区间可成立，但与已采信读数合用要求 `a=3/4`，故拒绝。当前 `S=2,Hmax=10`、浓度 1 时，联合口径在 `S=4` 的上界为 10，可签 2 mL 后转入待洗；包围盒口径在 `S=4` 的上界为 12，须拒 2 mL，但可签 1 mL（`S=3` 上界恰为 10）；两种口径都拒 3 mL。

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
