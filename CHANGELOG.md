# 更新日志

本文件是 HACS/GitHub Release 的正文来源：`tools/publish_release.py` 会取出对应版本的
小节作为 release 说明，缺失就不允许发布。版本号写在 `manifest.json`。

## [未发布]

只有 CI 基线，没有行为变化，因此不发版。

- **真实 HA 的回归基线从 2026.2.3 提到 2026.10.4**：`real-home-assistant` 作业改用
  Python 3.14 + `pytest-homeassistant-custom-component==0.13.375`（该版本钉住
  `homeassistant==2026.10.4`，是 harness 跟上的最新 HA；2026.12 还没有对应版本）。
  静态核对过 2026.11/2026.12 的破坏性变更：本集成没有用被弃用的 `ATTR_IDENTIFIERS`
  等 device info 常量，`DeviceInfo` 全走关键字参数，flow result 只用
  `async_show_form`/`async_abort`，不受影响。
- **stub 套件也跑 3.14**：`pytest` 矩阵加一档，跟真实 HA 作业保持同一个解释器。
- 两处测试里的 `asyncio.iscoroutinefunction` 换成 `inspect.iscoroutinefunction`：
  前者在 3.14 起弃用、3.16 移除。
- `hacs.json` 的 `homeassistant: 2024.11.0` **没有上调**：它是安装门槛，上调会直接
  掐掉老版本用户通过 HACS 收更新的通道，而收益只是“声明更贴近实测”。README 里改为
  写明实测基线，不再默认老版本一定兼容。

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
