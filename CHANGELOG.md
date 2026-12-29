# 更新日志

本文件是 HACS/GitHub Release 的正文来源：`tools/publish_release.py` 会取出对应版本的
小节作为 release 说明，缺失就不允许发布。版本号写在 `manifest.json`。

## [未发布]

（留空给下一轮。）

## [0.12.1] - 2026-12-29

0.12.0 的按设备分流收口：把双链路在"只剩一条链路、链路刚被主动关掉、设备刚回退回来"这些
边角上会静默走错链路或判错在线状态的地方修掉。

### 修复

- **回退到厂商链路的设备会补订阅**：本地 broker 断开后设备回到云端链路，而那条连接的主题是
  拨号时定下的——不补订阅它的上报主题，命令照样发得出去，状态却再也不更新。
- **在线状态按设备所在链路判定**：以前看的是"有没有任意一条链路连着"，一条断开会把另一条
  链路上的油烟机一起判成离线；现在两条链路各答各的，问到的就是那台设备本身。
- **命令不再乱投链路**：已经在本地链路上的油烟机不会再被塞进厂商链路，被钉在云端的设备也
  不会落到本地链路——投到没人听的 broker 上还报成功的路径已经堵掉，现在直接说没有链路。
- **厂商链路关掉后能重新拉起来**：所有设备都在本地时厂商连接会被主动关闭，之后本地 broker
  掉线正需要它回来；以前只认表格里那条已取消的任务，于是永远不肯重拨。
- **拨号不再干等一个已经拒绝的 broker**：连接被拒时两次尝试即放弃，不用等满二十秒才判死。
- **raw frame 走设备自己的链路**：`async_send_frame` 与开关命令共用同一套路由。
- **选项页保存不再丢云端钉住**：设备恰好不在当前设备列表里（离线、或某次响应少一台）时，
  那条 pin 不会被当成"取消勾选"抹掉。
- **实时推送关掉时说清是哪个开关**：此时 MQTT 机型的命令通道根本不会建立，报错直接指出是
  这个选项关着，而不是让你"稍等几秒再试"；设置时还会先打一条 warning。
- **诊断导出把 `cloud_devices` 的 guid 一起脱敏**：`entry.options` 是原样回显的，以前同一份
  dump 里设备表是脱敏的、钉住列表却是裸 guid。

### 工程

- 新增 34 项测试：`test_mqtt_split.py` 32 → 51 项（回退补订阅、钉住不落本地、命令不跨链路、
  按链路的在线状态、诊断脱敏、探测证据），`test_online_state.py` +5（按链路判在线、链路
  缺失的三种组合），`test_mqtt.py` +5（提前放弃、运行中补订阅、连接成功后清失败计数），
  `test_config_flow.py` +2（钉住不被表单抹掉），`test_entry_lifecycle.py` +2（重新认证与
  重试在入口处的分界），`test_offline_start.py` +1（缓存会话缺 `user_id` 时补取）。
  逐条做过"删掉实现即失败"的反证。测试基线 1006 → 1045。
- README 补了一句：「实时推送」这个开关同时关掉 MQTT 机型的命令通道。

## [0.12.0] - 2026-12-26

按设备分流：一个账号下可以同时有走本地 broker 的设备和走厂商云的设备。


### 新增

- **每设备一条链路**：配了本地 broker 时，同时开两条 MQTT 连接——一条拨本地端点、一条拨
  厂商。每条连接只订阅、只轮询自己名下的设备，命令按设备所在链路发出。以前是"整个账号一条
  连接、一个端点"，混合部署（一台改过 DNS、一台没改）必然有一半连不上。
- **自动探测**：设备只在**于本地链路上被听到**之后才移过去。油烟机收到 130 轮询并用状态帧
  回答即算听到；没有轮询帧的品类（如蒸烤箱）等它自己上报，听到同样算数。没应答的设备留在
  云端链路。
- **云端钉住（`cloud_devices`）**：「选项 → 常规 → 保留在云端 broker 的设备」多选。勾上的
  设备不参与探测、本地链路不订阅它。
- **自动回退**：本地链路断开时，已移过去的设备立刻回到云端链路；本地恢复后重连再探测回来。
  所有设备都在本地时，云端连接会被主动关闭。
- **诊断字段**：`coordinator.mqtt_transports`（两条链路各几台设备、是否连着）与
  `coordinator.mqtt_cloud_devices`（脱敏后的钉住设备）。

### 边界

- **探测靠听**：本地 broker 上没有任何应答、设备也不主动上报时，它不会被移过去——这是有意
  的，避免"选项写了本地地址"就被当成"设备已经到了本地"。
- **探测只在启动与本地链路重连时跑**：设备挪了位置（换房间、DNS 变了）需要重载集成或等一次
  重连。
- **REST / SSE 机型无关**：`deviceSource == 1` 的设备本来就不走 MQTT，不在分流范围内。

### 工程

- 新增 `tests/test_mqtt_split.py`（32 项）：选项容忍的形状、每设备路由四条分支、两条链路的
  订阅范围、探测只确认应答/被听到的设备、非风扇品类不发轮询帧且只提示一次、轮询只打本链路
  设备、命令路由与回退、链路按需启停、诊断字段。
- 测试基线 974 → 1006。

## [0.11.0] - 2026-12-25

这一版补的是 0.10.0 留下的那个「断网重启起不来」：油烟机的 MQTT 身份只由 `app_guid`
派生，不需要 token，所以第一次成功登录时把账号缓存下来，之后云端不可达也能按缓存启动。

### 新增

- **离线冷启动**：开机时云端不可达、但 entry 里已有 `app_guid` 和设备表时，不再抛
  `ConfigEntryNotReady`，而是从缓存启动。MQTT 数据面照常工作（本地 broker 场景下完全可用），
  REST 那一半保持安静，等网络回来后由下一轮轮询自己恢复。
- **`startup.py`**：把"打开账号"与"能不能用缓存"从 `__init__.py` 里拆出来，成为可单测的
  纯逻辑——什么算可用缓存、哪种失败该走重新认证、哪些字段允许回写。
- **诊断字段 `cold_start_offline`**：从 dump 就能分辨"这次是离线起来的"和"轮询坏了"。

### 边界

- **第一次配置仍然需要云**：没有 `app_guid` 就没有 MQTT 身份，缓存也没有。
- **REST / SSE 机型离线无数据**：`deviceSource == 1` 的数据面是云端 HTTPS，缓存救不了。
- **冷启动不写 entry**：登录失败时客户端 token 为空，写回去会抹掉仍可能有效的 refresh token，
  所以离线路径只读不写。
- **密码被服务端作废时仍走重新认证**：`RokiAuthError` 不会被缓存放过——那需要用户处理。

### 工程

- 新增 15 项测试（`tests/test_offline_start.py` 14 项 + 诊断 1 项）：缓存判定（缺
  `app_guid`、缺设备表都不算可用）、在线/离线分支、重新认证优先于缓存、离线不回写会话、
  本地伪造的 `app_guid` 不入库、在线时才落盘的差异比较。
- `_store_session` 换成了纯函数 `session_patch` / `session_update`，`__init__.py` 只剩应用
  分支。

## [0.10.0] - 2026-12-25

这一版回答"能不能不用云"。答案是**能，但做法是把云端那一段搬回家里**，不是连上设备：
老板 / ROKI 的油烟机没有局域网 API（不像美的在设备上开本地端口），它只往
`mqtt.myroki.com:1883` 拨一条**明文 TCP** 连接，没有 TLS 也没有证书校验。把这个名字指到
家里的 broker，油烟机自己就回来了。这一版给的是：一个能改的端点、一个能自证的观察工具、
一份把代价写清楚的文档。

### 新增

- **MQTT 服务器 / MQTT 端口选项**（常规设置）。留空＝照旧走官方云端；填了就把 MQTT 数据面
  指到别处。之所以还需要这个选项：DNS 覆盖对"域名 + 1883"天然生效（集成和油烟机拨的是
  同一个名字），但 broker 跑在另一台机器上、或 1883 已被 HA 自带的 Mosquitto 占用时，
  覆盖不了。主机名只接受裸主机或 IP，粘成 `http://…` 或 `host:port` 会被拒并提示，
  不会被悄悄解释成另一个主机。
- **`tools/local_probe.py`**：一个只用来观察的最小 MQTT broker。跑起来、把 DNS 指过去、
  重启油烟机联网，它会打出每个连入客户端的 client id、订阅和消息，并认得出 17 字节源
  guid 后面跟 `131` 的状态帧。跑完自己给结论（连上了 / 连上但没上报 / 一个连接都没有），
  三种情况各自的排查顺序也写好了。它同时可以兼任第一次端到端测试的 broker：把它的地址填进
  集成选项，集成就能通过它跟油烟机说话。
- **README「本地直连（实验）」**：原理、三步、验证办法、以及**会失去什么**——App 远程
  控制、固件 OTA、`deviceSource == 1` 的 REST/SSE 设备（HTTPS 数据面，改 DNS 无效）、以及
  断网且 token 过期时 entry 起不来。

### 诊断

- 诊断包新增 `mqtt_endpoint`（实际拨的 host:port）和 `mqtt_local_override`，让"为什么它
  还在连公网"能从 dump 里直接看出来，而不是靠猜。

### 工程

- 默认 broker 地址在 `const.py` 与 `mqtt.py` 各存一份：`mqtt.py` 会被 `tools/roki_cli.py`
  按文件路径单独加载（没有包上下文），不能加相对导入。两份的一致性由
  `test_the_client_and_the_options_agree_on_the_default_broker` 守住。
- 新增 14 项测试：端点解析（空 / 只有主机 / 主机+端口 / URL / 越界端口 / 默认值一致）、
  选项表单（保存、留空丢弃、粘 URL 被拒）、coordinator 真的把选项传到 socket（用假客户端
  记录拨号地址）、诊断导出。

### 未做

- **离线启动**：不连云也能起 entry。设备列表、`app_guid` 和 token 现在都来自云端账号，
  断网重启且 token 过期时 entry 会 `ConfigEntryNotReady`。要做成真离线，得允许用缓存设备表
  跳过登录——但这会碰到认证路径，没有真机验证之前不做。
- **REST / SSE 设备本地化**：数据面是 HTTPS 到 `api.myroki.com`，只能改固件或做 TLS 中间人，
  两条都不现实。这类设备注定继续走云。
- **常驻本地 broker**：这一版只提供观察工具，不替用户选 broker。真要长期跑，用 Mosquitto
  之类的正经 broker，`local_probe.py` 的协议实现只够验证。

## [0.9.1] - 2026-12-09

一轮只动内部的收尾：没有新设备、没有新实体、用户可见的行为只有一处——重复的推送帧
不再把每个实体重算一遍。实测数据来自 `tools/bench_runtime.py`（4 台 REST 设备、
每台 51 个属性）：一次轮询本身约 33 µs，所以这轮修的不是“算得太慢”，而是重复劳动。

### 性能

- **设备列表改为一次建索引**。`device_ids` 原来每次访问都新建一份 list，
  `is_rest_device()`/`device_info_for()` 每次线性walk一遍设备表，而 `mqtt_device_ids`
  是“对每个设备再判一次 transport”，n 台设备就是 O(n²)。现在 `__init__` 里一次性
  建好 tuple / dict / frozenset，`devices` 被整体替换（重扫、测试）时按列表身份自动重建。
  SSE/MQTT 收帧路径的 `in self.device_ids`（list 扫描）也改成 dict 命中。
  实测：`mqtt_device_ids` 1.15 µs → 0.17 µs，`_fleet_is_idle` 1.39 µs → 0.37 µs。
- **driver 的传感器/命令表只构建一次**。`ProfileDriver.sensors()` 每次调用都会重做
  base 合并、枚举转换和 `dataclasses.replace`，而 sensor/binary_sensor/button 三个平台
  各调一次，fan/light/number/select 又各自要命令表。现在按实例缓存（driver 本来就按
  设备缓存，且与 profile 列表同生命周期），对外仍返回浅拷贝，调用方改动自己的副本
  不会污染缓存。副作用是坏 profile 行不再被 7 个平台各警告一次。
  实测：`ProfileDriver.sensors()` 10.0 µs → 0.18 µs。
- **重复的推送帧大多不再发布**。SSE 流和 MQTT 每 10 s 的轮询应答经常携带和当前完全相同的
  快照，过去每一帧都会 `async_set_updated_data`，把该设备的全部实体重算一遍 state 与
  attributes，并顺手把「在线」传感器的「最近上报」时间戳改一次——每台 MQTT 油烟机因此
  每天往 recorder 写近 8600 条只有时间戳不同的记录。现在先归一化、与现有值逐键比较，
  没有新键也没有新值就丢弃这一帧。丢弃是有上限的：同一设备距上次发布超过
  `OFFLINE_AFTER_POLLS × MQTT 轮询间隔`（50 s）时，重复帧照常发布，所以新鲜度属性不会
  被冻住，而写入量降到约 1/5。MQTT 的 `_last_seen` 由收帧处自己打点，不依赖发布。
- **空快照 debounce 不再整份复制**。所有设备都正常上报时（最常见路径），原来也会
  `dict(data)` 复制一遍；现在只在确实要“暂存上一轮值”时才重建，否则原样透传。
- **`normalize_properties` 走快路**：纯数字串不再先 `strip()` 再 `lstrip("-")` 造两个副本，
  非字符串属性直接透传。51 键 6.8 µs → 5.1 µs。
- **`RokiEntity.prop()` 只取一次 `properties`**：原来 `key in self.properties` 与
  `self.properties[key]` 各读一遍 coordinator 数据，每次 state 写入都发生。

### 修复

- **`normalize_properties("--5")` 不再抛 `ValueError`**。旧的判断是
  `text.lstrip("-").isdigit()`，两个负号也会通过，然后死在 `int("--5")` 上；现在只接受
  一个可选负号，其余形态原样保留。
- **测试桩不再整体替换 `homeassistant.exceptions`**。`test_online_state.py` 自带的 stub
  会把 conftest 装好的模块换掉，导致单独跑 `tests/test_profile_driver.py` 时
  `ConfigEntryNotReady` 丢失、两项测试失败（全量跑碰巧因导入顺序通过）。改为在已有
  模块上补齐，跑任意子集都一致。

### 工程

- 新增 `tools/bench_runtime.py`：借用 `tests/conftest.py` 的 stub 直接量轮询、索引、
  driver 表和单实体 state 的耗时，只打印不断言，用来对比前后版本。
- **真实 HA 的回归基线从 2026.2.3 提到 2026.10.4**：`real-home-assistant` 作业改用
  Python 3.14 + `pytest-homeassistant-custom-component==0.13.375`（该版本钉住
  `homeassistant==2026.10.4`，是 harness 跟上的最新 HA；2026.12 还没有对应版本）。
  静态核对过 2026.11/2026.12 的破坏性变更：本集成没有用被弃用的 `ATTR_IDENTIFIERS`
  等 device info 常量，`DeviceInfo` 全走关键字参数，flow result 只用
  `async_show_form`/`async_abort`，不受影响。`hacs.json` 的安装门槛没上调，理由同
  0.9.0：上调会掐掉老版本用户经 HACS 收更新的通道，README 改为写明实测基线。
- 把 `ruff` 的扩展规则集（F/B/SIM/C4/PERF/ARG/RET/UP）清到只剩 ARG——剩下 20 条都是
  HA 要求的平台函数签名（`hass`/`config_entry`）和协议回调的未用参数，删掉会破坏接口。
  PERF401 五处改 `extend`，SIM300 四处“要求能力 ⊆ 可用能力”的判断收进
  `devices/base.py:platform_allows()`，C420 一处改 `dict.fromkeys`。

### 测试

- 离线套件 861 → **886 项通过**，覆盖率 86.17%（门槛 85%）。新增：设备索引（未知 guid、
  列表替换重建、只构建一次）、spec 表缓存（三张表各自复用、副本隔离、坏行只警告一次、
  改 profile 需重建 driver）、debounce 透传与暂存、重复帧/静默上限/新键/新值四种发布
  路径、`normalize_properties` 的十种输入。
- `tests_ha` 6 项在真实 HA 2026.10.4 上通过；`ruff check custom_components` 干净。

## [0.9.0] - 2026-12-07


一次“把欠账还清”的版本：不新增设备支持，减少一个会失败的控制、减少无意义的云端请求，
并把发布和测试的门槛写进代码。**升级后 REST 接入的油烟机会少一个「倒计时」实体**，
这是有意为之，见下。

### 行为变更

- **REST 接入的油烟机不再有「倒计时」实体**。倒计时命令在 HTTPS 接口上没有实现
  （MQTT 设备才有），以前它只是被标成“未验证”仍会随选项生成，拖动必然报错。
  现在驱动增加 `unsupported_capabilities()` 钩子，REST 油烟机在 `capabilities` 与
  `available_capabilities` 两处都扣除 `timing`；即使打开「允许未验证的控制」也不会
  再出现这个滑块。MQTT 接入的油烟机不受影响，实体与行为完全不变。
- **全部设备安静时会拉长轮询**。所有 REST 设备都处于关机/待机、且没有倒计时在跑时，
  连续两轮确认后把间隔拉长：SSE 已连接 3 倍、未连接 2 倍，上限 300 秒；任何设备恢复
  工作或设了倒计时就立刻回到原间隔。MQTT 的 10 秒轮询不受影响，离线判定窗口不变。

### 修复

- **删掉协调器里重复的 `_countdown_known_positive`**。同名方法定义了两遍，后一份覆盖
  前一份，并且调用了仓库里根本不存在的 `self._remaining_minutes()`；两处实际都没有
  调用方（倒计时判定早已迁到 `countdown.CountdownBook`）。死代码留着只会误导下一个
  改这里的人，现已删除并在 `_coerce_short_frame_timing` 注明逻辑归属。

### 可观测性

- **诊断包新增 `coordinator.polling`**：`mode` 为 `batch` / `single` / `per-device` /
  `per-device (batch refused, latched)` 之一，另外给出 `supports_batch`、
  `batch_unsupported` 与 `polled_devices`。用户报告“状态更新慢”时，不必再从日志里
  猜批量接口是不是被云端拒绝了。

### 工程

- **发布脚本进仓库**：`tools/publish_release.py` 一条命令完成“读版本 → 校验 CHANGELOG
  小节 → 解析 commit → 确认 tag 不存在 → 打包 → 建 tag → 发正式 Release → 上传资产 →
  下载回验 sha256 → 确认 `releases/latest`”。支持 `--check`（只校验不写）与 `--dry-run`；
  任何一步不符合预期就停下，不会留下半个发布。本仓库的 Actions 至今 0 次运行，发布只能
  走本机，这个脚本把原先手工的步骤固定下来。
- **覆盖率门禁**：`pyproject.toml` 配置 `[tool.coverage.*]`，对离线套件能真正覆盖的
  纯逻辑模块设 85% 下限（当前 86%），CI 的 pytest job 改为 `pytest tests/ --cov`。
  无法离线的平台/HTTP 模块列在 `omit` 里，由 `tests_ha` 在真实 HA 上验证。
- **继续拆分大文件**：学习模式（约 165 行）拆到 `coordinator_learn.py` 的 `LearnMixin`，
  协调器只保留轮询、倒计时与推送；选项流的取数/文件/格式化工具（约 200 行）拆到
  `flow_helpers.py`，`config_flow.py` 只留步骤逻辑。
- **`tests_ha` 4 → 6**：新增“REST 油烟机不生成倒计时实体”和“诊断导出已脱敏且带轮询
  模式”两项，后者是唯一会跑真实序列化路径的地方。
- **文档口径**：`PROFILES.md` 明确 profile 传感器没有翻译层（中文 `map` 就是显示层），
  因此内置 `stove.yaml`/`dishwasher.yaml` 保留中文映射而不对齐机器值；`README.md` 补两条
  FAQ（0.9 之后倒计时消失、空闲降频）。

### 测试

- 离线套件 861 项通过（0.8.1 为 846），新增：空闲降频六个分支、诊断轮询模式、发布脚本
  九项（含资产摘要不符与“没成为 latest”两种失败路径）。
- `tests_ha` 6 项在真实 HA 2026.2.3 上通过；`ruff check custom_components` 干净；
  门禁覆盖率 86%。

### 升级

- HACS 直接更新到 v0.9.0。若你的自动化引用了油烟机的倒计时实体（`number.*_countdown`），
  且设备是 REST 接入的，请改用设备面板或在官方 App 里设置；MQTT 设备无变化。
- 手动：下载下方 `robam_roki.zip`，解压覆盖 `custom_components/robam_roki/` 后重启。

### 已知限制（未变）

- 学习模式只对 MQTT 帧有效，REST / SSE 设备仍只能只读接入。
- 自定义 profile 里声明的 `property` 控制与带参数 `invoke` 仍不生成实体。
- 灶具、消毒柜等 profile 设备的工作状态是中文文本（原因见 `PROFILES.md` 4.3 的说明）。
- 本仓库的 GitHub Actions 至今没有产生过任何 run（`actions/runs` 为空），与代码无关，
  需在账号侧排查；发布因此由 `tools/publish_release.py` 完成。

## [0.8.1]

- 批量属性请求被 401/403 拒绝不再当成会话过期：锁存后逐台重试，真过期仍会进入重新验证。
- 学习模式缺快照时不再编造“属性被清空”的假 diff；动作与分组各自有上限并标记 `truncated`。
- 诊断包的 `options` 也走脱敏；CI 固定 `pytest-homeassistant-custom-component==0.13.316`。

## [0.8.0]

- 诊断包修复 `password_hash` 泄漏；烤箱/蒸箱工作状态改为枚举（破坏性）。
- 多设备轮询合并为一次请求，不支持时锁存回落；driver 匹配按设备缓存。
- 学习模式拆到 `learn.py`；`hacs.json` 改为下载 release 资产；`tests_ha` 接入 CI。

## [0.7.0]

- 密码只存 md5 摘要、token 用 refresh_token 续期、app guid 兜底不再静默。
- 油烟机工作状态改枚举（破坏性）；轮询 30 s → 60 s，MQTT 轮询独立为 10 s。
- 新增“重新扫描设备”；卸载只清理自己写的草稿；协调器显式传 `config_entry`。

## [0.6.0]

- 修登录死锁、推送被轮询覆盖、SSE 连接状态失真、repairs 提示串号、在线查询堆积。
- 首次探测改为并行；接入 ruff 并纳入 CI。
