# StockBoard 当前进度

> 最后更新：2026-11-25（北京时间）
> 本文件只记录**当前状态、现行架构、剩余待办和关键红线**。历史过程见 `git log`；运维细节见 `docs/DATA_PIPELINE.md`。

## 一句话状态

生产链路稳定：数据采集、前端 4 契约、watchdog 即时推送、午/尾盘格局推送、掐班告警均已上线并通过 CI 与生产核验。当前没有阻塞上线的 bug；11-24/25 两轮巡检发现的噪声、无消费方链路与 runner 时区隐患均已处理，11-26 拍板又下线两项（对账工具 `data_reconcile.py`、watchdog 空转窗口），当前无待拍板项。12-06 三项同车推送 `901b8aec5ca`（盯盘推送行尾带持仓成本 / 关注名单 10→8 人 / `tradedPlayerIds` 同日并集修复），周末不跑班，生效与验收点=周一 12-07 09:26 首班。

验证基线：`f76a8b4e7b3`（全量复测问题收口；当前代码以 main 最新提交为准，本行不随每次提交刷新）。CI 与生产 bundle 以线上为准：门禁与部署班见 Actions 运行历史，线上主 bundle 以站点 index.html 的引用为准（本文件不再写死指纹）。

## 当前页面

| 路由 | 页面 | 说明 |
|---|---|---|
| `/market` | 选股 | 今日定性、出击、周期/六情绪、盘面模块 |
| `/market/auction` | 竞价详情 | AuctionTab 在此复用，独立 `/auction` 路由已删除 |
| `/rankings` | 排行榜 | 收益/净值排序，今日操作筛选 |
| `/stocks` | 重仓共识 | A 股 Top20，只按合计仓位/人均口径展示 |
| `/flow` | 调仓共识 | A 股 Top20，净买入/买入人数/卖出人数三视图 |
| `/player/:id`、`/stock/:code` | 详情 | 选手详情、股票详情 |
| `/info/:code/:iid`、`/board/:bk_code` | 资讯/板块详情 | 辅助详情 |

已删除：`/copy` 抄作业页、独立 `/auction` 路由、纪律卡、V5/评分漏斗、per-player 静态详情页。

## 当前数据契约

生产静态数据位于 `stockboard-app/public/data/latest/`：

| 文件 | 当前结构/口径 |
|---|---|
| `players.json` | `{date, rankTime, players[]}`；选手含 `id/name/userId/watched/prevClose/today`。`prevClose` 5 字段，缺失写 `null`。 |
| `stocks.json` | `{date, snapshot: 1130|close, updatedAt, stats[]}`；`stats[]={code,name,h,tp,ap}`，数据保留全市场，前端展示时过滤 A 股。 |
| `today.json` | `{date, updatedAt, tradedPlayerIds, emContract, tradeConsensus}`。`tradeConsensus` 含全市场 `totalTrades/totalBuyers` 与 A 股口径 `aTotalTrades/aTotalBuyers`（11-18 自然班起写入；旧快照缺字段时前端回退全市场口径）。`tradedPlayerIds` = 当日有调仓的选手，11:30→15:15 **同日**并集；上一版不是当日则从空集起算（2026-12-03 修复跨日累积）。 |
| 市场 2 切片 | `lianban_bid.json` / `market_breadth.json`，均为平铺 JSON（`broken_pool.json` 11-20、`hot_rank.json` 11-25 先后下线删除）。 |

A 股判定：6 位数字代码；港股为 5 位。两个共识页只在展示层滤港股，数据文件仍保留全量，便于回退。

## 当前调度

| 时间/频率 | 触发 | 目标 |
|---|---|---|
| 09:25 | cron-job.org `workflow_dispatch: auction.yml` | 竞价扫描 + 推送 + 发版（LLM 影子选股已于 11-19 下线） |
| 09:26–14:51 共 20 班 | cron-job.org `workflow_dispatch: crawl.yml`，body 含 `inputs.trigger_source=cron` | 市场切片 + 选手 rank/midday/market 快照 |
| 15:15 | cron-job.org `repository_dispatch: crawl-eod` | close 全量快照 + Release sync |
| 15:45 | cron-job.org job `8880763`，`repository_dispatch: crawl-cancel-check` | 掐班告警，external trigger，去重状态落 `.github/state/crawl-cancel-alert.json` |
| 09:26–15:56 每 5 分钟（脚本实际检测 09:26–15:05，午休/盘后班自跳过） | cron-job.org `repository_dispatch: watchdog` / 09:30 `watchdog-open` | 关注选手即时钉钉 |

`crawl.yml` 的 20 个定时 job 已统一带 `trigger_source=cron`，run-name 显示 `[cron]`；掐班告警只认这些定时班与 `crawl-eod`，push/手动补跑不再误报。

## 现行关键机制

### 采集与数据

- rank/midday/close 走 `player_snapshot.py --no-token`，payload 与前端一致，不带 token。
- 12 worker 并发，按玩家原始下标汇总，保持 2N/3N 调用序列。
- 当前榜单上限 300：`EM_RANK_LIMIT` 默认 300，回滚可设 500。
- 实测全天 4-JSON 链路请求数：`75 + 2772 + 4158 = 7005`（1386 人），按实测口径达标；6575 是按 1300 人估算的旧标称值，不再作精确验收线。
- 调仓共识写入 `today.json.tradeConsensus`，每班全量覆盖不做并集；人数按选手去重，笔数不去重，方向未知不猜测。
- EM rtV2 `beginDate/endDate` 必须传 `YYYYMMDD`，token/no-token 两条路径均已统一。

### 推送

- 13:05 午盘格局推送末尾附加 A 股调仓 Top5 + 重仓 Top5，只推 6 位代码；正文打印到日志供核对。
- 尾盘格局推送窗口放宽到 `1440–1460`，去重状态 `jiarenmens/data/.cycle_push_state.json` 已纳入 `crawl.yml` 精确提交清单。
- `cycle_push.py` 任一环节异常都会写 `/tmp/cycle_push_failed` 并返回非零，不再被 `continue-on-error` 静默吞掉。

### watchdog

- watchlist 单一真源：`jiarenmens/src/config/watched.py`，当前 8 人（2026-12-02 加入 没有封不住的板，2026-12-03 移出 新生代柚子04 / 再也不硬抗了）；前端 `FALLBACK_WATCHED` 仅为旧缓存兜底。
- 平台明细只有日粒度，“即时”= 当日该笔首次出现或成交次数增加的时刻。
- 去重键为 `(选手, 股票, 方向) + 成交次数`；次数增加补推“追加”。
- 每笔调仓行尾带持仓成本（2026-12-03）：`cbj` = 东财 App 成本价（摊薄口径）+ 现仓% + 浮盈%；同一选手同一只票只标一次（当天先卖后买的两行是同一个仓位）；清仓式卖出回溯当日状态里上一班的成本快照算“这笔”，首班前已清仓只标“已清仓”，隐藏号不推成本。零额外请求。
- 状态放 Actions cache `watchdog-state-*`；日报读同一状态，跳过已即时推送的操作。
- 已删除过期 `fetch_base_player()` / 首班 seed 基线：per-player JSON 已下线，旧逻辑每早 9×3 次 404 空耗且无可推基线。
- 首班基线移除后，若 crawl 已部署当日操作但 watchdog 尚未推过，watchdog 会正常补推；日报仍按 watchdog state 去重，不会重复响铃。

### 掐班告警

- GitHub 原生 schedule 曾延迟到次日 01:28，已停用。
- 当前由 cron-job.org 15:45 触发 `crawl-cancel-check`；脚本限制北京时间 15:40–16:30 才检查。
- 只认 `repository_dispatch(crawl/crawl-eod)` 和带 `[cron]` 的 workflow_dispatch。
- workflow 有 `concurrency`、状态提交三次重试和 `alert-on-failure`；消息只列本次新增的 cancelled run。

## 当前验证

| 项 | 结果 |
|---|---|
| 前端单测 | `269 passed`（11-19 基线；282 − 删除的六情绪对拍 13 例；11-24 复核） |
| 前端构建 | `vite build` 成功，7 precache entries（bundle 344KB / gzip 121KB） |
| 后端单测 | `324 tests OK (skipped=3)`（12-03 复核；构成：287 + fmt_time 时区 4 + 人气榜下线锁 11 + runner 时区 10 + tradedPlayerIds 跨日 1 + 盯盘持仓成本 11；在 Asia/Shanghai、UTC、America/New_York 三种宿主机时区下结果一致） |
| 语法/YAML | `py_compile`、workflow YAML、`git diff --check` 全绿；pyflakes 31 → 1（仅剩 `watchdog.py` 的 `urllib.request`，测试经它打桩，有意保留） |
| CI | 代码门禁 success，部署 success；门禁单测输出经 `sed` 改写行首 `::`，不再出现假红注解（11-24） |
| 生产数据（11-19 close） | `players/stocks/today` 全部当日 close 快照，`traded=1257`，`emContract.ok=true` |
| 涨停池断供修复 | 11-19 EOD 班新步骤首跑成功：`limit_pool MAX=11-19` 当日落库；炸板池自愈 11-16/17/18 三天缺口 |
| 生产日巡检（11-24，对象 11-23） | 92 run 全绿、班次与基线逐类一致；竞价/午盘/尾盘三次钉钉送达；热层日快照 15:20 落盘，`limit_pool` 当日 146 条、池日连续；线上 7 切片均为当日 |
| 生产日巡检（12-03，对象当日） | 73 run 全绿（watchdog 50 / 采集 21 / 竞价 1 / 掐班告警 1）、注解 0、被吞失败步骤 0；关键班日志与热层日快照五表均当日（`limit_pool` 88 条，与宽度表 zt=88 一致）；线上 6 切片当日；10 人名单首个全天 watchdog 49/50 班 `10/10 可用`。唯一发现 = `tradedPlayerIds` 跨日累积（见下表），班次全绿掩盖了它 |

## S5/G4 验收记录（2026-11-19 文书收口）

| KPI | 目标 | 实测（11-18/19） | 结论 |
|---|---|---|---|
| K1 请求量口径 | rank 75 + midday 2N + close 3N | EOD 日志 `4164 = 1388×3`；全天 ≈7015 | ✅ |
| K2 全天总量 | 旧标称 7805±10% | 7015（按实测口径；N 随榜单 1386→1388 波动，旧标称不再作精确线） | ✅（口径已改实测） |
| K3 rank 恰好 75 次 | 5 榜×300 | rank 班日志 75 次分页 | ✅ |
| K4 盘中班 0 次选手接口 | 18 班 | 盘中班仅市场+宽度步骤 | ✅ |
| K5 两时点快照 | midday 2N / close 3N，仅 close 加收益 | player_snapshot 设计与日志吻合 | ✅ |
| K6 watchdog 🆕/↩️ | 不退化 | `9/9 人可用`，去重键不变 | ✅ |
| K8 20 班无缺口 | 20 班全成 | 11-19: 85 success/1 failure（哨兵事故班已补跑） | ✅ |
| 班时 ≤基线50% | 正常 5.2-7.4min / EOD 24.4min | 盘中 0-1min / midday 4min / EOD 6min（≈15-25%） | ✅ 大幅超额 |
| K9 emContract 哨兵 | ok=false → 全站🟡 0 请求 | 哨兵两分支单测 + 网络异常归一 | ✅ |
| 20+21 班计数分开 | EOD 专班独立 | crawl-eod 单独班次与告警窗口 | ✅ |

**G4 视为达成**（N6 周期/六情绪历史缺口为登记在案的已接受退化，不计失败项；弱转强/broken_pool 于 11-19 经用户拍板整体下线，见下）。

## 剩余待办 / 观察

| 项 | 状态 | 说明 |
|---|---|---|
| ~~11-18 三项自然班观察~~ | **已全过**（11-19 核验） | midday A股字段 1321/366 写入；13:05 推送含 A股共识段；15:45 告警班 success |
| ~~涨停池断供 P0~~ | **已修复**（11-19 `dccf3833715`） | 11-18 晨手工补热层三天 + crawl.yml 加 `--pool` 生产者（当晚 EOD 首跑成功，`limit_pool MAX=11-19`）+ 竞价班池日落后 >4 自然日 `::warning::` 守卫 |
| ~~哨兵网络异常打死整班~~ | **已修复**（同上） | 11-19 09:29 EM 抖动 ReadTimeout 未捕获连坐 rank 提交；现网络异常归一 `ok=false` 优雅降级 |
| ~~LLM 影子选股~~ | **已下线**（11-19 拍板） | llm-1000 删除后 11-14 起无新产出、回测不转正；引擎/回测/归档/前端卡/DEEPSEEK env 全删 |
| ~~下线功能残留清理~~ | **已完成**（11-19） | 线上冻结 JSON×3 / sixEmotion 全家×4 / HeaderStats / verify_slices / calibrate_probability / strike_gate_backtest / 过时文案 |
| ~~弱转强+broken_pool 全链~~ | **已下线**（11-20 拍板"删干净"） | 后端 stage_candidates 弱转强块与 `_broken_map`、crawl.yml 炸板池步骤、`backfill_broken.py`/`xuangubao.py`/`broken_pool.json` 切片、前端 leaderBattle 加分块与 prevBroken 参数链、MarketTab 死 CSS、cycle_push 文案、data_reconcile ⑤⑥对账块；测试 fixture 同步 |
| ~~契约守卫收紧~~ | **已完成**（11-20） | `test_qa_s1_contracts.py` A股字段从"可选兼容"改"必须有"（精确集合断言） |
| ~~test.yml 失败告警~~ | **已完成**（11-20） | 补 alert-on-failure job（钉钉 notify_failure 同款模式） |
| ~~S5/G4 证据链~~ | **已收口**（11-20 文书，见上表） | K2 按实测口径结案 |
| ~~班次守卫固定误报 + 门禁假红~~ | **已修复**（11-24） | 守卫改为「rank/midday 窗口过后、当日快照没进 git 才告警」（原 09:38、11:15 两个常规班每天固定误报）；门禁单测管道把行首 `::` 改写成普通文本（原每次挂 1 条“上传热层失败 500”假红）。运维描述同步见 `docs/DATA_PIPELINE.md` §3.1、§8 |
| ~~推送封板时间差 8 小时~~ | **已修复**（11-24 闲时巡检） | `cycle_push.py:fmt_time` 裸 `fromtimestamp` 在 UTC runner 上把封板时间显示成北京-8h，且「午后上板 ≥13:00」判定恒假；改显式 `BJ_TZ` + 4 例时区回归测试（`TZ=UTC` 下也过） |
| ~~盘中班冗余上传热层~~ | **已收紧**（11-24 闲时巡检） | crawl.yml 上传步骤限收盘专班（`class == close`）：盘中班唯一写入 breadth-rt 每班自实时整行重写（自愈），不值得 3×3.2MB 删旧传新。省 ~9s/班 × 21 班 + ~450MB/天流量 + 63 次/天资产删传操作；竞价班（不可重采数据）与收盘班上传语义不变 |
| ~~watchdog 空转班收窄~~ | **已完成**（11-26 拍板） | cron-job.org 按"分钟表全小时共享"约束拆 5 个 job：8465227→hours[10,14]、新建 8948179(11:01-26)/8948180(13 点)/8948181(15:01)；0926/0930冲刺/0936 三个不动。67→50 班/日，省 17 班空转（~5-7 min runner/天），nextExecution 回读验证无缝衔接 |
| ~~`data_reconcile.py`~~ | **已下线**（11-26 拍板） | 9-14 对账巡检工具使命已完成；审计目标已陆续下线、自 11-20 起无法加载且 6 天无人察觉。无代码/测试/workflow 引用；历史在 git |
| ~~`tradedPlayerIds` 跨日累积~~ | **已修复**（12-03 巡检） | `player_snapshot.build_today_doc` 并集时不校验上一版日期，而 09:26 哨兵只写 `emContract`、其余字段原样保留 → 昨日集合每天被带进今天，自 11-17 重构起累积到 3029（榜单仅 1402 人）。影响面 = 排行页「今日操作」筛选/小圆点与选手页「今日有操作」标签：12-03 显示 761 人、真实 513 人，248 个当日 0 笔的选手被误标（12-02 为 804/505/299）；不涉及钉钉/选股/采集。修复 = 并集只认 `prev.date == date`，同日并集保留（收盘个别人抓取失败时兜底）；回归测试 `test_today_tradedPlayerIds_跨日不并集` 修复前红、修复后绿。推送后次日 11:30 午盘班起线上干净（上午仍是前一日收盘的旧集合，属盘前既有语义） |
| 盯盘推送带持仓成本 | **已完成**（12-03 用户需求） | 持仓接口 `cbj`（东财 App 成本价，摊薄口径）+ 现仓% + 浮盈% 跟在每笔调仓行尾，零额外请求；同一选手同一只票只标一次；清仓后接口把 cbj 清零，故当日状态 `cost` 存上一班成本快照供卖出算“这笔”，首班前已清仓只标“已清仓”，隐藏号不推成本。11 例回归测试（含旧缓存状态无 `cost` 键不炸）；用 12-03 最后一条推送（15:01 班）重建新旧格式人工核对过 |
| 关注名单 12-03 调整 | **已完成**（12-03 用户指定） | 移出 新生代柚子04（900351276）/ 再也不硬抗了（900439290），10 → 8 人；userId 映射按先例留作备查，前端 `FALLBACK_WATCHED` 与人数锚定测试同步；`test_watchdog` 两个“隐藏号样例”用例改为从在册名单动态取人（固定样例已两次随名单移出失效），名单再变不用改它们 |
| ~~人气榜链路~~ | **已下线**（11-25 用户拍板） | 前端与线上 bundle 引用为 0。删除 crawl.yml「人气榜快照」步骤、竞价主流程里的 am 快照、`HotRankStore`、`export_market.export_hot_rank`、`hot_rank.db` 与 `hot_rank.json`；市场切片 3 → 2，提交白名单同步。每班省 2–4s、每天少 22 次东财请求；历史数据留在 git 历史里。`test_hot_rank_retired.py` 10 例下线锁防复发，两个提交步骤在临时仓库 + 远端里模拟 15 场景全过 |
| runner 时区加固 | **已完成**（11-25） | `release_db`（8 处 `date.today()`：日/周快照命名、超龄清理、库龄闸门、marker）、`auction_spider._validate_date`、竞价班陈旧池守卫、`visibility.update` 的「今天」统一改显式北京日期（runner 是 UTC，现行班次恰在北京 09:25 后所以此前未咬人）；`test_runner_timezone.py` 10 例冻结时钟回归，把口径换回 UTC 后 8 例失败，证明测试有判别力 |
| pyflakes 清理 | **已完成**（11-25） | 31 → 1：删未用导入 15 处、无占位符 f-string 8 处、死赋值 6 处（逐个确认不含业务逻辑：`mainlines` 为 09-06 删 V5 漏斗的遗留、`last`/`t0` 只写不读等） |
| ~~tradingCalendar 2027~~ | **已完成**（11-07 `384763a948b`） | 国办通知 11-05 发布后已录入（含元旦），`COVERAGE_YEAR=2027`；跨 2028 需用新通知更新 |

没有需要立即拍板的生产阻塞项。可选专项：watchdog Actions cache 架构优化（当前不是已确认故障，暂不做）。

## 关键红线

1. `midday/close` 的 no-token payload 不能带回 `ctToken/utToken/randomCode/deviceId`。
2. 缺失值一律显示 `—`，不能用 0 冒充。
3. A 股=6 位数字，港股=5 位；展示层过滤，不改数据契约。
4. `tradeConsensus` 每班全量覆盖，不做并集。
5. `crawl.yml` 的 `concurrency.cancel-in-progress: false` 不能改回 `true`。
6. `crawl-eod` 的 `types: [crawl-eod]` 是 15:15 专班命脉，不能删。
7. `.codebuddy/` 不进 git，不删除；3 个 legacy 回测脚本保持只读归档，旧实施计划与 superpowers 旧设计稿已清理。
8. cron-job.org API key 只留在本地，不进聊天、日志、git 或静态产物。

## 回滚点

- 当前全量修复：`git revert f76a8b4e7b3`。
- watchdog 首班基线清理：`git revert 6820c28112a`。
- 掐班告警外部触发改造：`git revert 708253c86988`。
- 静态数据回退：4 契约文件被 git 跟踪，按对应数据 commit 回退；db 热层由 Release 三层存储兜底。
