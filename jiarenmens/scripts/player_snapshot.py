#!/usr/bin/env python3
"""P1 · MVP 数据层：4 JSON 契约生产者（feature ``player-data-refactor`` / Sprint 1）。

子命令（AC-1.3 / 架构 §7.3 请求量口径）::

  --rank     09:26 榜单唯一一次：rtV1 ``rt_get_rank`` 5 榜 × 300（75 分页）→ players.json
             → **恰好 75 次**榜单 API 调用（K3）
  --midday   11:30：**2 调用/人** = 调仓 1 页（当日过滤）+ 持仓，**NO yield API**
             → stocks.json(snapshot=1130) / today.json / players[].today（2600 次 @N=1300）
  --close    15:15：**3 调用/人** = 调仓 1 页 + 持仓 + **收益 yield（额外一次，仅此处）**
             → 收盘覆盖 + prevClose 更新（3900 次 @N=1300）

  4-JSON 链路全天选手请求 = 75 + 2N + 3N = **6575**（N=1300，K1 精确保真）。

硬约束（S1 / AQ3=B / AQ5=A / D3 / F6）：
  * 产物**仅写 /tmp 或 --out 临时目录**；``resolve_out`` 硬拒绝任何
    线上 ``stockboard-app/public`` 生产路径（含大小写变体 / symlink / ``..`` / ``//``，
    线上 stocks.json 保持旧 ``stockStats[]``）。
  * ``userId`` 硬连线自排行榜每行 ``userid`` 字段（AQ5=A）：**无回退分支、
    无逐人补解析调用**；缺字段即显式失败（Failure ≠ Fact）。
  * 调仓固定 1 页（``EM_TRADE_PAGES`` 默认 1），``beginDate=endDate=当日``，不取历史 40 条。
  * ``SB_DATA_V2=0`` → no-op kill switch；原子写统一走 ``src/utils/atomic.py``（F6）。
  * ``--demo`` / ``--fixtures`` 为离线 dry-run 通道（零网络副作用）；``--live`` 复用
    既有 EM 客户端（``api_detail._call_api_new`` + ``PlayerListSpider``），S1 默认不启用。
"""
import argparse
import json
import os
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from src.config.watched import WATCHED_PLAYERS  # noqa: E402  (AQ2=A 单一真源)
from src.utils.atomic import _atomic_json  # noqa: E402  (F6 原子写)
from src.spiders.api_detail import NEW_USER_IDS as WATCHED_USER_IDS  # noqa: E402
# M-02：复用既有 EM 协议实现（仅 import / reuse，绝不修改这两个 tracked 文件）。
from src.spiders import api_detail as _api_detail  # noqa: E402  (_call_api_new / _load_tokens)
from src.spiders.player_list import PlayerListSpider  # noqa: E402  (rtV1 榜单)

BJ_TZ = ZoneInfo("Asia/Shanghai")

# ── rtV1 榜单契约（与 src/spiders/player_list.py 保持一致；AQ5=A 硬连线 userid）──
RANK_API_URL = "https://emdcspzhapi.dfcfs.cn/rtV1"
V2_API_URL = "https://spzhapi.dfcfs.cn/rtV2"
RANK_TYPES = {"10004": "总榜", "10003": "年榜", "10001": "月榜",
              "10000": "周榜", "10005": "日榜"}
RANK_PAGE_SIZE = 20
DEFAULT_RANK_LIMIT = 300          # 5 榜 × 300 / 20 = 恰好 75 次（K3）
DEFAULT_TRADE_PAGES = 1           # D3：固定 1 页，作用域仅本链路
RANK_TIME = "09:26"
SNAPSHOT_MIDDAY = "1130"
SNAPSHOT_CLOSE = "close"
# 契约 §3.1：players[].today.updatedAt ∈ {11:30, 15:15}（快照时点常量，非完整 ISO）。
# 注意：stocks.json / today.json 的 updatedAt 仍是完整 ISO（§3.2/§3.3），二者语义不同。
TODAY_LABEL = {SNAPSHOT_MIDDAY: "11:30", SNAPSHOT_CLOSE: "15:15"}

# M-02：rtV2 handler 名（与 src/spiders/api_detail.crawl_player_all_data 完全一致）。
V2_YIELD_HANDLER = "combination_yield_detail_handler"
V2_POSITION_HANDLER = "CombinationHoldPositionPermitHandler"
V2_TRADES_HANDLER = "CombinationRelocatePositionHandler"

# 关注名单来自 src/config/watched.py 单一真源（AQ2=A，见上方 import），
# 顺序 = 置顶顺序；本模块不再保留内联副本，改名单只需改一处。

ONLINE_MARKER = "public/data/latest"
DEFAULT_OUT = Path(tempfile.gettempdir()) / "player-data-refactor-s1" / "out"

# M-03 加固：真实生产目录（大小写不敏感 FS 下 PUBLIC/DATA/LATEST 变体亦指向同一 inode）。
# ROOT = .../jiarenmens，ROOT.parent = 仓库根；线上产物位于 <repo>/stockboard-app/public/。
PROD_PUBLIC = ROOT.parent / "stockboard-app" / "public"
PROD_LATEST = PROD_PUBLIC / "data" / "latest"

# 4 个静态 JSON 分片（严格 4 个，PRD-Q4=6B：不产第 5 个 JSON）。
PLAYERS_JSON = "players.json"
STOCKS_JSON = "stocks.json"
TODAY_JSON = "today.json"


# ═══════════════════════════════════════════
# 公共小工具（S2 由 AQ2=A 统一迁入 src/ 共享模块；S1 各自内联保持自包含）
# ═══════════════════════════════════════════

def read_json(path, default=None):
    """安全读 JSON；缺失/截断返回 default（carry-forward 的失败兜底）。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default


def bj_now():
    return datetime.now(BJ_TZ)


def today_bj():
    return bj_now().strftime("%Y-%m-%d")


def bj_iso():
    return bj_now().replace(microsecond=0).isoformat()


def kill_switch_active():
    """``SB_DATA_V2=0`` → no-op kill switch（Epic 4 灰度开关）。"""
    return os.environ.get("SB_DATA_V2", "").strip() == "0"


def _canonical(path):
    """M-03：realpath + normcase + casefold 归一化，抹平大小写 / symlink / ``..`` / ``//`` / 尾斜杠。

    ``os.path.realpath`` 解析 symlink 与 ``..``；``os.path.normcase`` 在 macOS 上
    **不**做大小写折叠（实测 normcase('/X/PUBLIC') 仍为 '/X/PUBLIC'），故必须再叠加
    ``casefold()`` 才能覆盖 ``PUBLIC/DATA/LATEST`` 这类大小写变体绕过。
    """
    return os.path.normcase(os.path.realpath(str(path))).casefold()


def _is_production_out(value):
    """M-03：判断候选 --out 是否指向（或等于/包含于/祖先于）任何线上生产路径。

    三层判定（任一命中即拒绝，S1 期间拒绝 ALL 生产路径）：
      1. 大小写不敏感子串 ``public/data/latest``（覆盖绝对路径 / 相对路径 / ``..``
         穿透 / 双斜杠 / 尾斜杠 / 尚不存在的路径）；
      2. 归一化后与 ``PROD_LATEST`` / ``PROD_PUBLIC`` 做双向路径前缀比对
         （candidate 落在生产目录内，或 candidate 是生产目录的祖先 —— 拒绝整棵树）；
      3. inode 级 ``os.path.samefile`` 兜底：目录真实存在时，符号链接 / 大小写
         变体与生产目录同 inode 也拒绝（macOS 大小写不敏感 FS 实证）。
    """
    cand = _canonical(Path(value).expanduser().resolve())
    marker = os.path.normcase(ONLINE_MARKER).casefold()
    if marker in cand:
        return True
    for base in (_canonical(PROD_LATEST), _canonical(PROD_PUBLIC)):
        if cand == base or cand.startswith(base + os.sep) \
                or base.startswith(cand.rstrip(os.sep) + os.sep):
            return True
    # inode 比对（仅在两端都存在时有意义；不创建任何目录）
    resolved = os.path.realpath(str(Path(value).expanduser().resolve()))
    for prod_path in (PROD_LATEST, PROD_PUBLIC):
        try:
            if os.path.exists(resolved) and os.path.exists(prod_path) \
                    and os.path.samefile(resolved, str(prod_path)):
                return True
        except OSError:
            pass
    return False


def resolve_out(value):
    """S1 硬约束：产物仅允许 /tmp 或 --out 临时目录，绝不写线上 public/（AQ3=B）。

    M-03：由大小写敏感 deny-list 升级为 ``realpath + normcase + casefold`` 双向
    归一化 + inode samefile 兜底，覆盖大写变体 / ``..`` / ``//`` / symlink /
    相对路径+尾斜杠等所有绕过形式。S2 接入 crawl.yml 时才移除守卫（属 S2 scope）。
    """
    if _is_production_out(value) and os.environ.get("SB_WRITE_PROD") != "1":
        out = Path(value).expanduser().resolve()
        raise SystemExit(
            f"拒绝写入线上路径 {out}；默认仅允许 /tmp 或 --out 临时目录（AQ3=B）；"
            f"CI 接入需显式设置 SB_WRITE_PROD=1")
    out = Path(value).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    return out


# ═══════════════════════════════════════════
# EM 客户端：FixtureClient（离线 dry-run / 单测）与 EmClient（S2 真实接入）
# ═══════════════════════════════════════════

class FixtureClient:
    """离线客户端：读 ``bundle.json`` 或内联 dict，零网络副作用，记录每次调用供单测断言。"""

    def __init__(self, path=None, data=None):
        self.calls = []
        bundle = data if data is not None else (read_json(path, {}) or {})
        self.rank = bundle.get("rank", {})
        self.yield_ = bundle.get("yield", {})
        self.position = bundle.get("position", {})
        self.trades = bundle.get("trades", {})

    @classmethod
    def from_data(cls, data):
        return cls(data=data)

    def rank_page(self, rank_type, offset, count):
        self.calls.append(("rank_page", rank_type, offset, count))
        return list(self.rank.get(rank_type, []))[offset:offset + count]

    def player_yield(self, zh_id, user_id):
        self.calls.append(("yield", zh_id))
        return dict(self.yield_.get(zh_id, {}))

    def player_position(self, zh_id, user_id):
        self.calls.append(("position", zh_id))
        return list(self.position.get(zh_id, []))

    def player_trades(self, zh_id, user_id, begin_date, end_date, page):
        """D3：beginDate=endDate=当日，固定 1 页，不取历史 40 条。"""
        self.calls.append(("trades", zh_id, begin_date, end_date, page))
        return [dict(t) for t in self.trades.get(zh_id, [])
                if begin_date <= t.get("trade_date", "") <= end_date]

    def rank_calls(self):
        return sum(1 for c in self.calls if c[0] == "rank_page")


class EmClient:
    """真实 EM 客户端（``--live``；S2 workflow 接入，S1 默认不启用 / 零网络副作用）。

    M-02：不再自建 HTTP 请求。改为**只读复用**既有 EM 协议实现
    （绝不修改 ``api_detail.py`` / ``player_list.py`` 这两个 tracked 文件）：

      * rtV2（收益 / 持仓 / 调仓）→ ``src.spiders.api_detail._call_api_new`` +
        ``_load_tokens``：登录态 ``ctToken``/``utToken`` 放进 args，``randomCode`` /
        ``deviceId`` / ``clientVersion`` / UA / Referer / ``code==0`` 校验 / 重试 /
        超时全部由既有 helper 统一注入（2026-11-10 迁移后真实协议，[A6]）。
      * rtV1（榜单）→ ``src.spiders.player_list.PlayerListSpider.fetch_rank_players``
        / ``fetch_player_list``：既有 session(UA/Referer) + ``result=="0"`` 校验 +
        20/页分页；``userid`` 由 AQ5=A 硬连线。

    ★ 诚实登记的残留 gap（S2 用录制/真实响应收口，本 Sprint **不伪造**）：
      1. 既有 ``fetch_rank_players(rank_type, max_count)`` 内部自带分页并返回
         **归一化**行（键 ``zh_id``/``user_id``/``name``），而 ``cmd_rank`` 的
         ``rank_page(offset, count)`` 期望**单页** rtV1 原始行（键 ``zjzh`` /
         ``userid`` / ``zhuheName``）。二者接口不同、无法「一页一调用」干净对齐；
         本类按 rank_type 缓存一次 spider 结果，反适配键名后按 offset/count 切片。
         真实 HTTP 次数由 spider 内部分页决定，与 §7.3 的 75 次分页口径不完全
         等价 —— 属 S2 workflow 接入对齐项，不在 S1 假装有 75 次真实请求。
      2. ``_call_api_new`` 返回 ``data`` 内层对象，各 handler 字段形态不同。本类
         **复用** api_detail 既有换算口径（``_pct`` / ``_safe_float`` /
         ``_parse_positions``）做最小结构化适配；真实字段与阈值仍须 S2 用录制
         响应核对，不臆造字段值。
      3. token 缺失时 ``_require_tokens`` 显式失败（诚实失败，不静默当成功）。
    """

    def __init__(self, spider=None, tokens=None, rank_limit=None):
        self.calls = []
        # 默认接真实 helper；单测注入 mock 以验证参数构造、零网络。
        self._spider = spider if spider is not None else PlayerListSpider()
        self._tokens = tokens if tokens is not None else _api_detail._load_tokens()
        self._rank_limit = rank_limit or DEFAULT_RANK_LIMIT
        self._rank_cache = {}

    # ── rtV2：统一走既有 _call_api_new（token / randomCode / deviceId / UA）──
    def _require_tokens(self):
        """登录态 token 缺失 → 诚实失败（对齐 api_detail.crawl_player_all_data）。"""
        if not self._tokens or not self._tokens.get("ctToken") \
                or not self._tokens.get("utToken"):
            raise RuntimeError(
                "EM 登录态 token 缺失（EM_CT_TOKEN/EM_UT_TOKEN 或 em_tokens.json）；"
                "拒绝伪造成功，--live 采集诚实失败")
        return self._tokens

    @staticmethod
    def _combination_id(zh_id):
        """真实协议 ``combinationId`` 为 int（api_detail: ``int(zh_id)``）。"""
        try:
            return int(zh_id)
        except (TypeError, ValueError):
            return zh_id

    def _base_args(self, zh_id, user_id):
        """与 api_detail.crawl_player_all_data 的 ``base`` 完全一致：
        ``ctToken``/``utToken`` 放 args 内 + 公开 ``userId`` + ``combinationId``。"""
        tokens = self._require_tokens()
        return {"ctToken": tokens["ctToken"], "utToken": tokens["utToken"],
                "userId": str(user_id),
                "combinationId": self._combination_id(zh_id)}

    def player_yield(self, zh_id, user_id):
        self.calls.append(("yield", zh_id))
        args = self._base_args(zh_id, user_id)
        data = _api_detail._call_api_new(V2_YIELD_HANDLER, args, self._tokens) or {}
        # 复用 api_detail 既有换算口径把 rtV2 净值字段适配为 prevClose 契约字段。
        # 月/年收益沿用 api_detail 的 monthYieldRate / yearYieldRate（无 View 后缀的原始值）；
        # 字段缺失写 None 而非 0.0 —— 不可用 0 冒充缺失（Failure ≠ Fact）。
        month = data.get("monthYieldRate")
        year = data.get("yearYieldRate")
        return {"totalReturn": _api_detail._pct(data.get("totalYieldRate")),
                "dailyReturn": _api_detail._pct(data.get("dayYieldRate")),
                "monthlyReturn": _api_detail._pct(month) if month not in (None, "") else None,
                "yearlyReturn": _api_detail._pct(year) if year not in (None, "") else None,
                "netValue": _api_detail._safe_float(data.get("netWorth"))}

    def player_position(self, zh_id, user_id):
        self.calls.append(("position", zh_id))
        args = self._base_args(zh_id, user_id)
        raw = _api_detail._call_api_new(V2_POSITION_HANDLER, args, self._tokens)
        parsed = _api_detail._parse_positions(str(zh_id), raw) or []
        # 复用 _parse_positions 输出，映射为 aggregate_stock_stats 期望的键名。
        return [{"code": r.get("stock_code", ""), "name": r.get("stock_name", ""),
                 "ratio": r.get("position_ratio", 0.0), "profit": r.get("profit_ratio", 0.0)}
                for r in parsed]

    def player_trades(self, zh_id, user_id, begin_date, end_date, page):
        """D3：单页 + ``beginDate=endDate=当日`` 当日过滤，不取历史 40 条。"""
        self.calls.append(("trades", zh_id, begin_date, end_date, page))
        args = self._base_args(zh_id, user_id)
        args.update({"beginDate": _compact_date(begin_date), "endDate": _compact_date(end_date),
                     "pageNum": page, "pageSize": RANK_PAGE_SIZE})
        data = _api_detail._call_api_new(V2_TRADES_HANDLER, args, self._tokens) or {}
        out = []
        for row in (data.get("pages") or []):
            biz = str(row.get("bizDate", "") or "")
            trade_date = f"{biz[:4]}-{biz[4:6]}-{biz[6:8]}" if len(biz) == 8 else biz
            if begin_date <= trade_date <= end_date:      # 当日过滤（Failure ≠ Fact）
                out.append({"trade_date": trade_date,
                            "stock_code": str(row.get("stkCode", "") or "")})
        return out

    # ── rtV1：复用既有 PlayerListSpider（result=="0" / UA / Referer / 20 分页）──
    def rank_page(self, rank_type, offset, count):
        self.calls.append(("rank_page", rank_type, offset, count))
        if rank_type not in self._rank_cache:
            normalized = self._spider.fetch_rank_players(
                rank_type, max_count=self._rank_limit) or []
            # AQ5=A 硬连线 userid：归一化行反适配为 rtV1 原始行键（非回退分支）。
            self._rank_cache[rank_type] = [
                {"zjzh": str(r.get("zh_id", "") or ""),
                 "userid": str(r.get("user_id", "") or ""),
                 "zhuheName": str(r.get("name", "") or "")}
                for r in normalized]
        return list(self._rank_cache[rank_type])[offset:offset + count]

    def fetch_all_players(self):
        """全榜合并去重入口 → 直接复用 PlayerListSpider.fetch_player_list。"""
        return self._spider.fetch_player_list(max_per_rank=self._rank_limit) or []

    def rank_calls(self):
        return sum(1 for c in self.calls if c[0] == "rank_page")


# ── no-token 直连客户端（11-16 周一 midday 卡死后新增）────────────────
# 与前端 useEmPlayer.js::requestOnce 的 payload 形状逐字一致：
#   args 只带公开 userId + combinationId（调仓另带分页），顶层
#   client/clientType/clientVersion；**绝不携带 ctToken/utToken**（A6）。
# 已实测 position/trades/yield 三块均 code=0（2026-11-16 盘中）。
NO_TOKEN_VERSION = "11.5.5_3.0.0.261105130728749"
NO_TOKEN_METHODS = {
    "yield": "combination_yield_detail_handler",
    "position": "CombinationHoldPositionPermitHandler",
    "trades": "CombinationRelocatePositionHandler",
}
NO_TOKEN_TIMEOUT = 8          # 与前端 TIMEOUT_MS 一致
NO_TOKEN_MAX_RETRY = 1        # 与前端 MAX_RETRY 一致
NO_TOKEN_NO_RETRY_CODES = {"9035", "9061", "-1", "400", "empty"}


def _compact_date(value):
    """EM rtV2 的 beginDate/endDate 只接受紧凑 YYYYMMDD；带连字符会静默返回 totalPages=0。

    2026-11-16 事故实证：同一选手传 `2026-11-16` → 空，传 `20261116` → 当日 5 条。
    入参仍是契约内的 YYYY-MM-DD（D3 客户端过滤用），只在发往接口的 args 里转换。
    """
    return str(value or "").replace("-", "")


class NoTokenClient:
    """只读 no-token 直连：midday/close 用，绕开登录态 token 的 3×20s 串行挂死。

    * 每次调用 ``calls.append`` 与 EmClient 同格式，K1 次数口径不变。
    * 短超时 8s + 1 次重试（仅瞬时故障）；确定性失败不重试（Failure ≠ Fact）。
    * 线程安全性：每个 worker 独占一个实例（cmd_snapshot 按 player 建实例），
      ``calls`` 列表由调用方汇总，不在多线程间共享。
    """

    def __init__(self, timeout=NO_TOKEN_TIMEOUT, max_retry=NO_TOKEN_MAX_RETRY,
                 transport=None):
        self.calls = []
        self.timeout = timeout
        self.max_retry = max_retry
        self._transport = transport or requests.post

    def _post(self, args, method):
        payload = {"args": args, "method": method, "client": "ios",
                   "clientType": "cfw", "clientVersion": NO_TOKEN_VERSION}
        for attempt in range(self.max_retry + 1):
            if attempt:
                time.sleep(0.5)
            try:
                resp = self._transport(V2_API_URL, json=payload,
                                       timeout=self.timeout)
                data = resp.json()
                code = str(data.get("code", ""))
                if code in ("0", ""):
                    return data.get("data") or {}
                if code in NO_TOKEN_NO_RETRY_CODES:
                    return {}
            except Exception:
                pass   # 瞬时故障 → 重试; 次数耗尽后按"无数据"返回
        # 显式失败不伪造数据：返回空集合，由上层「无数据」语义处理。
        return {}

    def _base_args(self, zh_id, user_id):
        return {"userId": str(user_id), "combinationId": str(zh_id)}

    def player_position(self, zh_id, user_id):
        self.calls.append(("position", zh_id))
        raw = self._post(self._base_args(zh_id, user_id),
                         NO_TOKEN_METHODS["position"])
        # no-token 返回板块分块 list：[{data:[{stkMktCode,__code,__name,
        # positionRateDetail,webYkRate}]}] → 摊平成 stats 期望的行。
        out = []
        for block in (raw if isinstance(raw, list) else []):
            for row in (block.get("data") or []):
                code = str(row.get("__code") or "")
                if not code:
                    code = str(row.get("stkMktCode", "") or "").split("|")[-1]
                out.append({
                    "code": code,
                    "name": str(row.get("__name") or ""),
                    "ratio": _api_detail._safe_float(row.get("positionRateDetail")),
                    "profit": _api_detail._safe_float(row.get("webYkRate")),
                })
        return out

    def player_trades(self, zh_id, user_id, begin_date, end_date, page):
        self.calls.append(("trades", zh_id, begin_date, end_date, page))
        args = self._base_args(zh_id, user_id)
        args.update({"pageNum": page, "pageSize": RANK_PAGE_SIZE,
                     "beginDate": _compact_date(begin_date),
                     "endDate": _compact_date(end_date)})
        data = self._post(args, NO_TOKEN_METHODS["trades"])
        rows = data.get("pages") if isinstance(data, dict) else data
        out = []
        for row in (rows or []):
            if not isinstance(row, dict):
                continue
            biz = str(row.get("bizDate", "") or "")
            trade_date = f"{biz[:4]}-{biz[4:6]}-{biz[6:8]}" if len(biz) == 8 else biz
            if begin_date <= trade_date <= end_date:   # D3 当日过滤
                out.append({
                    "trade_date": trade_date,
                    "stock_code": str(row.get("stkCode", "") or ""),
                    # 调仓共识所需字段（2026-11-16）：接口原本就返回，此前被丢弃。
                    # 保留全字段不增加任何 HTTP 请求（K1 请求数口径不变）。
                    "stock_name": str(row.get("stkName", "") or ""),
                    "bs": str(row.get("bsMark", "") or "").upper(),   # B=买 / S=卖
                    "time": str(row.get("relocateTime", "") or ""),
                    "position_ratio": str(row.get("positionRatio", "") or ""),
                    "price": str(row.get("relocatePrice", "") or ""),
                })
        return out

    def player_yield(self, zh_id, user_id):
        self.calls.append(("yield", zh_id))
        data = self._post(self._base_args(zh_id, user_id),
                          NO_TOKEN_METHODS["yield"])
        # 与 EmClient.player_yield 完全同构；缺失写 None（Failure ≠ Fact）。
        if not isinstance(data, dict):
            return {"totalReturn": None, "dailyReturn": None,
                    "monthlyReturn": None, "yearlyReturn": None, "netValue": None}

        def pct(key):
            v = data.get(key)
            return _api_detail._pct(v) if v not in (None, "") else None

        return {"totalReturn": pct("totalYieldRate"),
                "dailyReturn": pct("dayYieldRate"),
                "monthlyReturn": pct("monthYieldRate"),
                "yearlyReturn": pct("yearYieldRate"),
                "netValue": (_api_detail._safe_float(data["netWorth"])
                             if data.get("netWorth") not in (None, "") else None)}

    def rank_calls(self):
        return 0    # 榜单仍走 EmClient（rtV1 75 次口径不变）


# ═══════════════════════════════════════════
# 纯函数：4 JSON 契约的构建（单测直接断言）
# ═══════════════════════════════════════════

def dedupe_rank_rows(rows_by_type):
    """AQ5=A 硬连线数据路径：``userId`` **直接取每行 ``userid`` 字段**。

    已由真实 rtV1 响应验证该字段每行存在；**不实现任何「缺字段 → 回退 B /
    逐人补解析 / 回到用户确认」分支**（ADR-005）。缺字段或空值 → 显式抛错
    （Failure ≠ Fact），保证 players[] 永不出现缺失 userId。
    """
    out = {}
    for rows in rows_by_type.values():
        for row in rows:
            zh_id = str(row.get("zjzh", "") or "")
            if not zh_id:
                continue
            user_id = str(row.get("userid", "") or "")
            if not user_id:
                raise ValueError("AQ5=A：rt_get_rank 行缺少 userid 字段（禁止回退分支）")
            if zh_id not in out:
                out[zh_id] = {"id": zh_id, "name": row.get("zhuheName", ""),
                              "userId": user_id, "watched": False,
                              "prevClose": {}, "today": {}}
    return out


def force_insert_watched(players_map):
    """WATCHED_PLAYERS **无条件强制插入**（无论在不在首班榜内），watched=True。

    名单来自 ``src/config/watched.py`` 单一真源（AQ2=A，顺序 = 置顶顺序），
    本模块不另存副本。榜内者沿用其 ``userid``（AQ5=A 主路径）；榜外者取已知
    公开 userId 静态常量（同 ``api_detail.NEW_USER_IDS``，**0 额外请求**）。
    这不是 AQ5=A 禁止的条件回退分支：无字段探测、无逐人 API 补解析、不触发
    option B。
    """
    for zh_id, name in WATCHED_PLAYERS:
        if zh_id in players_map:
            players_map[zh_id]["watched"] = True
            continue
        user_id = str(WATCHED_USER_IDS.get(zh_id, "") or "")
        if not user_id:
            raise ValueError(f"S1：榜外 watched {zh_id} 缺已知 userId（禁止静默填空）")
        players_map[zh_id] = {"id": zh_id, "name": name, "userId": user_id,
                              "watched": True, "prevClose": {}, "today": {}}
    return players_map


def build_players_doc(date, players_map, prev_players=None):
    """players.json。``prevClose`` / ``today`` 从上一版 carry-forward（盘中不变）。"""
    prev_map = {p["id"]: p for p in (prev_players or {}).get("players", [])}
    players = []
    for item in players_map.values():
        merged = dict(item)
        old = prev_map.get(item["id"], {})
        merged["prevClose"] = old.get("prevClose", {})
        merged["today"] = old.get("today", {})
        players.append(merged)
    return {"date": date, "rankTime": RANK_TIME, "players": players}


def aggregate_stock_stats(position_by_player):
    """全量口径 ``stats[].{code,name,h,tp,ap}``（**无 quality qh/qtp/qap**）。"""
    agg = {}
    for rows in position_by_player.values():
        for row in rows:
            code = str(row.get("code", "") or "")
            if not code:
                continue
            entry = agg.setdefault(code, {"code": code, "name": row.get("name", ""),
                                          "h": 0, "tp": 0.0, "ap": 0.0})
            entry["h"] += 1
            entry["tp"] += float(row.get("ratio", 0.0) or 0.0)
            entry["ap"] += float(row.get("profit", 0.0) or 0.0)
    stats = sorted(agg.values(), key=lambda e: (-e["tp"], e["code"]))
    for entry in stats:
        entry["tp"] = round(entry["tp"], 2)
        entry["ap"] = round(entry["ap"], 2)
    return stats


def aggregate_trade_consensus(trades_by):
    """调仓共识（2026-11-16 新增）：按股票聚合当日买卖，人数按选手去重。

    输入 ``trades_by[zh_id]`` 是 ``player_trades()`` 的完整行（含 bs / stock_name /
    time）；同一选手对同一股票买多次只算 1 个买入人。排序按净买入人数、买入人数。
    * ``buy`` / ``sell`` = 买入 / 卖出该股的**选手数**（去重）；
    * ``buyTrades`` / ``sellTrades`` = 买入 / 卖出**笔数**；
    * ``net`` = buy − sell（净买入人数，负数为净卖出）；
    * ``lastTime`` = 该股最后一笔调仓的 HH:MM:SS（接口 relocateTime 尾部）。

    Failure ≠ Fact：bs 既非 B 也非 S 的行不参与人数统计（不猜测方向）。
    """
    agg = {}

    def slot(code, name=""):
        e = agg.setdefault(code, {"code": code, "name": name, "buy": 0, "sell": 0,
                                  "buyTrades": 0, "sellTrades": 0, "lastTime": ""})
        if name and not e["name"]:
            e["name"] = name
        return e

    for rows in trades_by.values():
        seen_buy, seen_sell = set(), set()   # 每个选手对每只股票的人数去重
        for row in (rows or []):
            if not isinstance(row, dict):
                continue
            code = str(row.get("stock_code", "") or "")
            if not code:
                continue
            bs = str(row.get("bs", "") or "").upper()
            if bs not in ("B", "S"):
                continue                       # 方向未知不猜测（Failure ≠ Fact）
            e = slot(code, str(row.get("stock_name", "") or ""))
            if bs == "B":
                e["buyTrades"] += 1
                seen_buy.add(code)
            else:
                e["sellTrades"] += 1
                seen_sell.add(code)
            t = str(row.get("time", "") or "")
            hhmmss = t[-8:] if len(t) >= 8 else t
            if hhmmss > e["lastTime"]:
                e["lastTime"] = hhmmss
        for code in seen_buy:
            agg[code]["buy"] += 1
        for code in seen_sell:
            agg[code]["sell"] += 1

    stocks = []
    for e in agg.values():
        e["net"] = e["buy"] - e["sell"]
        stocks.append(e)
    stocks.sort(key=lambda e: (-e["net"], -e["buy"], e["code"]))

    def valid_rows(rows):
        out = []
        for r in (rows or []):
            if not isinstance(r, dict):
                continue
            if not str(r.get("stock_code", "") or ""):
                continue
            if str(r.get("bs", "") or "").upper() not in ("B", "S"):
                continue
            out.append(r)
        return out

    def is_a(code):
        code = str(code or "")
        return len(code) == 6 and code.isdigit()

    def buyers(rows):
        return sum(1 for rs in rows
                   if any(str(r.get("bs", "") or "").upper() == "B" for r in rs))

    all_valid = [valid_rows(rows) for rows in trades_by.values()]
    a_valid = [[r for r in rows if is_a(r.get("stock_code"))] for rows in all_valid]
    return {
        "totalTrades": sum(len(rows) for rows in all_valid),
        "totalBuyers": buyers(all_valid),
        "aTotalTrades": sum(len(rows) for rows in a_valid),
        "aTotalBuyers": buyers(a_valid),
        "stocks": stocks,
    }


def build_stocks_doc(date, snapshot, updated_at, stats):
    """``snapshot`` 枚举硬校验：仅 1130 / close（架构 §3.2 / AC-1.3.3）。"""
    if snapshot not in (SNAPSHOT_MIDDAY, SNAPSHOT_CLOSE):
        raise ValueError(f"snapshot 枚举仅允许 1130/close，收到 {snapshot!r}")
    return {"date": date, "snapshot": snapshot, "updatedAt": updated_at, "stats": stats}


def build_today_doc(date, updated_at, traded_ids, prev_today=None, trade_consensus=None):
    """today.json：``tradedPlayerIds`` 11:30→15:15 **同日**并集 carry-forward；
    ``emContract`` **原样保留**（当日 sticky，不重置为 true，架构 §3.3）；
    ``tradeConsensus``（2026-11-16 新增）**用本班全量结果覆盖**，不做并集 —— 每班
    调仓接口都返回当日截至当前的完整明细，11:30 是 15:15 的子集，并集会重复计数。"""
    prev = prev_today or {}
    em = prev.get("emContract") or {"ok": False, "checkedAt": ""}
    # 并集只认同一交易日的上一版。09:26 哨兵只写 emContract、其余字段原样保留,
    # 所以午盘班读到的 prev 是昨天的文件 —— 必须从空集起算。2026-12-03 巡检实证:
    # 不判日期会让集合跨日无限累积(3029 vs 榜单 1402 人), 排行页把 248 个当日
    # 0 笔的选手标成「今日有操作」。同日并集保留: 收盘班个别人抓取失败时,
    # 午盘抓到的仍在集合里。
    prev_ids = list(prev.get("tradedPlayerIds", [])) if prev.get("date") == date else []
    return {"date": date, "updatedAt": updated_at,
            "tradedPlayerIds": sorted(set(prev_ids + list(traded_ids))),
            "emContract": em,
            "tradeConsensus": trade_consensus if trade_consensus is not None
                              else {"totalTrades": 0, "totalBuyers": 0,
                                    "aTotalTrades": 0, "aTotalBuyers": 0, "stocks": []}}


def patch_players_today(doc, updated_at, trade_counts, yield_by_player=None,
                        refresh_prev_close=False, today_label=None):
    """给 players[].today 打补丁。

    * ``updatedAt`` ∈ {11:30, 15:15}（契约 §3.1 快照时点常量 ``today_label``）；
      与 stocks.json / today.json 的完整 ISO ``updated_at`` 语义不同。
    * 仅 ``--close`` 用收益数据刷新 prevClose（AC-1.1：盘中不变，15:15 才更新）。
    * ``--midday`` 无收益数据：不触碰 prevClose、不臆造收益值。
    """
    label = today_label if today_label is not None else updated_at
    for player in doc["players"]:
        player["today"] = {"updatedAt": label,
                           "tradeCount": int(trade_counts.get(player["id"], 0))}
        if refresh_prev_close and yield_by_player and yield_by_player.get(player["id"]):
            y = yield_by_player[player["id"]]
            player["prevClose"] = {"totalReturn": y.get("totalReturn", 0.0),
                                   "dailyReturn": y.get("dailyReturn", 0.0),
                                   "monthlyReturn": y.get("monthlyReturn"),
                                   "yearlyReturn": y.get("yearlyReturn"),
                                   "netValue": y.get("netValue", 0.0)}
    return doc


# ═══════════════════════════════════════════
# 子命令
# ═══════════════════════════════════════════

def cmd_rank(out, client, date, rank_limit):
    """09:26：5 榜 × ceil(limit/20) 分页 = 恰好 75 次（limit=300 时确定性）。"""
    rows_by_type = {}
    for rank_type in RANK_TYPES:
        rows = []
        for offset in range(0, rank_limit, RANK_PAGE_SIZE):
            count = min(RANK_PAGE_SIZE, rank_limit - offset)
            rows.extend(client.rank_page(rank_type, offset, count))
        rows_by_type[rank_type] = rows
    players_map = force_insert_watched(dedupe_rank_rows(rows_by_type))
    prev = read_json(out / PLAYERS_JSON, None)
    doc = build_players_doc(date, players_map, prev)
    _atomic_json(out / PLAYERS_JSON, doc)
    return doc


def _one_with(worker, player, date, is_close, trade_pages, user_ids):
    """单 worker 独占 client 的采集单元；返回 calls 供主线程按序汇总。"""
    zh_id = player["id"]
    uid = user_ids[zh_id]
    pos = worker.player_position(zh_id, uid)
    trades = []
    for page in range(1, trade_pages + 1):
        trades.extend(worker.player_trades(zh_id, uid, date, date, page))
    yld = worker.player_yield(zh_id, uid) if is_close else None
    return zh_id, pos, trades, yld, list(worker.calls)


def cmd_snapshot(out, client, date, snapshot, updated_at, trade_pages,
                 client_factory=None, concurrency=1, progress_every=100):
    """11:30 / 15:15 两班（AC-1.3 / 架构 §7.3 精确请求量口径）。

    ``concurrency>1`` 时按选手并发（每 worker 独占 client_factory() 实例），
    结果**按原玩家顺序汇总** → ``client.calls`` 顺序与串行完全一致，
    K1 的 2N/3N 调用次数与顺序断言不变；``--demo`` 仍走串行零网络。

    调用集合（N = 选手数）：
      * ``--midday``：**2 调用/人** = 调仓 1 页（当日过滤）+ 持仓；**不调收益接口**。
      * ``--close`` ：**3 调用/人** = 调仓 1 页 + 持仓 + **收益（额外且仅此处）**。

    ``snapshot`` 保持 ∈ {1130, close}。产物在 midday 无收益数据时仍完整合法：
      * ``stocks.json``：仅由持仓接口聚合（midday 仍调 position），与收益无关；
      * ``today.json``：仅由调仓结果生成（midday 仍调 trades）；
      * ``players[].today``：仅由 tradeCount 打补丁；
      * ``players[].prevClose``：**盘中不变**，沿用 --rank carry-forward 值，
        仅 --close 用收益数据刷新 —— **不臆造任何收益值**（Failure ≠ Fact）。
    """
    if snapshot not in (SNAPSHOT_MIDDAY, SNAPSHOT_CLOSE):
        raise ValueError(f"snapshot 枚举仅允许 1130/close，收到 {snapshot!r}")
    is_close = (snapshot == SNAPSHOT_CLOSE)

    players_doc = read_json(out / PLAYERS_JSON, None)
    if not players_doc:
        raise SystemExit("需先跑 --rank 生成 players.json（09:26 榜单首班）")
    players = players_doc["players"]
    user_ids = {p["id"]: p["userId"] for p in players}

    yield_by, position_by, trades_by = {}, {}, {}

    def _one(player):
        zh_id = player["id"]
        uid = user_ids[zh_id]
        pos = client.player_position(zh_id, uid)
        trades = []
        for page in range(1, trade_pages + 1):
            trades.extend(client.player_trades(zh_id, uid, date, date, page))
        yld = client.player_yield(zh_id, uid) if is_close else None
        return zh_id, pos, trades, yld

    if concurrency > 1:
        if client_factory is None:
            raise ValueError("concurrency>1 需要 client_factory（每 worker 独占实例）")
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = {}
            for idx, player in enumerate(players):
                worker = client_factory()
                fut = pool.submit(_one_with, worker, player, date,
                                  is_close, trade_pages, user_ids)
                futures[fut] = idx
            results = {}
            done = 0
            for fut in as_completed(futures):
                results[futures[fut]] = fut.result()   # 按玩家原始下标存，完成顺序无关
                done += 1
                if progress_every and (done % progress_every == 0 or done == len(players)):
                    print(f"  [{snapshot}] {done}/{len(players)} 人已采集", flush=True)
            # 严格按玩家原始顺序汇总 → client.calls 顺序与串行完全一致（K1 口径）
            for idx in range(len(players)):
                zh_id, pos, trades, yld, calls = results[idx]
                position_by[zh_id] = pos
                trades_by[zh_id] = trades
                if is_close:
                    yield_by[zh_id] = yld
                client.calls.extend(calls)
    else:
        for player in players:
            zh_id, pos, trades, yld = _one(player)
            position_by[zh_id] = pos
            trades_by[zh_id] = trades
            if is_close:
                yield_by[zh_id] = yld

    traded_ids = [zh for zh, rows in trades_by.items() if rows]
    stats = aggregate_stock_stats(position_by)
    consensus = aggregate_trade_consensus(trades_by)
    _atomic_json(out / STOCKS_JSON, build_stocks_doc(date, snapshot, updated_at, stats))
    prev_today = read_json(out / TODAY_JSON, None)
    _atomic_json(out / TODAY_JSON,
                 build_today_doc(date, updated_at, traded_ids, prev_today, consensus))
    counts = {zh: len(rows) for zh, rows in trades_by.items()}
    patch_players_today(players_doc, updated_at, counts,
                        yield_by if is_close else None,
                        refresh_prev_close=is_close,
                        today_label=TODAY_LABEL[snapshot])
    _atomic_json(out / PLAYERS_JSON, players_doc)
    # apiCalls：本班实际 rtV2 调用数（client.calls 已含并发汇总/串行 append），
    # 2026-11-16 用户选 B 收口全天请求量口径：让日志打出实数而非靠推算。
    return {"snapshot": snapshot, "tradedPlayerIds": traded_ids,
            "stats": len(stats), "apiCalls": len(client.calls),
            "playerCount": len(players)}


def demo_bundle(date):
    """内置离线样例：5 榜少量行 + 收益/持仓/调仓，用于零网络 dry-run 展示 4 JSON 形状。"""
    sample = [("900293400", "月儿兰", "6838395742604432"),
              ("900351276", "新生代柚子04", "3208446625163740"),
              ("900461598", "大道可寻", "3019386220935090"),
              ("900000001", "甲选手", "1000000000000001"),
              ("900000002", "乙选手", "1000000000000002")]
    rank = {rt: [{"zjzh": z, "zhuheName": n, "userid": u} for z, n, u in sample]
            for rt in RANK_TYPES}
    all_ids = list(dict.fromkeys([z for z, _, _ in sample] + [z for z, _ in WATCHED_PLAYERS]))
    yield_ = {z: {"totalReturn": 100.0 + i, "dailyReturn": 1.5,
                  "monthlyReturn": -0.24, "yearlyReturn": 215.77, "netValue": 2.0}
              for i, z in enumerate(all_ids)}
    position = {
        "900293400": [{"code": "002086", "name": "东方海洋", "ratio": 99.0, "profit": 78.0}],
        "900351276": [{"code": "002086", "name": "东方海洋", "ratio": 50.0, "profit": 12.0},
                      {"code": "600715", "name": "文投控股", "ratio": 40.0, "profit": 3.0}],
        "900000001": [{"code": "600715", "name": "文投控股", "ratio": 20.0, "profit": 1.0}],
    }
    trades = {"900293400": [{"trade_date": date, "stock_code": "002086"}],
              "900000002": [{"trade_date": date, "stock_code": "600715"}]}
    return {"rank": rank, "yield": yield_, "position": position, "trades": trades}


def make_client(args, date):
    if args.live:
        return EmClient()                       # S2 workflow 接入；S1 零网络副作用
    if args.fixtures:
        return FixtureClient(path=Path(args.fixtures) / "bundle.json")
    if args.demo:
        return FixtureClient.from_data(demo_bundle(date))
    raise SystemExit("S1 离线 dry-run：需 --demo 或 --fixtures <dir>（真实 EM 调用属 S2 接入）")


def build_parser():
    ap = argparse.ArgumentParser(description="P1 4-JSON 契约生产者（Sprint 1，产物仅 /tmp）")
    grp = ap.add_mutually_exclusive_group(required=True)
    grp.add_argument("--rank", action="store_true", help="09:26 榜单首班 → players.json")
    grp.add_argument("--midday", action="store_true", help="11:30 → stocks/today/players.today")
    grp.add_argument("--close", action="store_true", help="15:15 → 收盘覆盖")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="输出目录（默认 /tmp/...；拒绝线上路径）")
    ap.add_argument("--fixtures", default="", help="离线 fixture 目录（含 bundle.json）")
    ap.add_argument("--demo", action="store_true", help="用内置样例离线 dry-run")
    ap.add_argument("--live", action="store_true", help="真实 EM 客户端（S2 接入，S1 不启用）")
    ap.add_argument("--no-token", action="store_true",
                    help="midday/close 用 no-token 直连并发（绕开登录态 token 串行挂死）")
    ap.add_argument("--concurrency", type=int, default=12,
                    help="--no-token 并 worker 数（默认 12；1 = 串行）")
    ap.add_argument("--date", default="", help="覆盖交易日 YYYY-MM-DD（默认北京当日）")
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    if kill_switch_active():
        print("[SB_DATA_V2=0] kill switch：no-op，未写任何文件")
        return 0
    out = resolve_out(args.out)
    date = args.date or today_bj()

    if args.rank:
        client = make_client(args, date)
        limit = int(os.environ.get("EM_RANK_LIMIT", str(DEFAULT_RANK_LIMIT)))
        doc = cmd_rank(out, client, date, limit)
        print(f"players.json → {len(doc['players'])} 人 / rankTime={doc['rankTime']} / "
              f"榜单分页 {client.rank_calls()} 次 → {out}")
        return 0

    snapshot = SNAPSHOT_MIDDAY if args.midday else SNAPSHOT_CLOSE
    pages = int(os.environ.get("EM_TRADE_PAGES", str(DEFAULT_TRADE_PAGES)))
    if args.no_token:
        if not args.live:
            raise SystemExit("--no-token 需配合 --live（demo/fixtures 已是零网络）")
        concurrency = max(1, min(32, args.concurrency))
        factory = lambda: NoTokenClient()
        client = factory()
        print(f"[no-token] 并发 {concurrency} worker / 每请求 {NO_TOKEN_TIMEOUT}s × "
              f"{NO_TOKEN_MAX_RETRY + 1} 次 → {snapshot}", flush=True)
        info = cmd_snapshot(out, client, date, snapshot, bj_iso(), pages,
                            client_factory=factory, concurrency=concurrency)
    else:
        client = make_client(args, date)
        info = cmd_snapshot(out, client, date, snapshot, bj_iso(), pages)
    print(f"stocks.json(snapshot={info['snapshot']}) / today.json / players[].today → "
          f"{info['stats']} 只票 / 调仓 {len(info['tradedPlayerIds'])} 人 → {out}")
    per_player = 3 if snapshot == SNAPSHOT_CLOSE else 2
    print(f"[apiCalls] {snapshot} 本班 rtV2 调用 {info['apiCalls']} 次 "
          f"(选手 {info['playerCount']} 人 × {per_player} = "
          f"{info['playerCount'] * per_player})", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
