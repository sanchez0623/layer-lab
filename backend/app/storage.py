from __future__ import annotations

import json
import math
import sqlite3
import threading
import zlib
from pathlib import Path
from typing import Any

from .domain import Dataset, utc_now
from .pagination import paginate
from .report_source import resolve_daily_source

# 模拟盘净值快照来源：实时 tick 与 /advance 数据集回放，统一写入 live 序列
# （/advance 是真实的账户状态推进，净值随状态落库，与 live-tick 路径一致）。
# ``replay`` 标签仍保留：读取端（list_paper_equity_daily 的 source 参数）可查
# 历史 replay 行，但当前写入路径不再产生新的 replay 数据。
PAPER_EQUITY_SOURCES = ("live", "replay")

# 与回测 equity_curve 对齐的字段（回测见 backtest.py 的 equity_curve.append）。
PAPER_EQUITY_FIELDS = (
    "date", "ts", "equity", "cash", "market_value", "beta_value",
    "invested", "position_qty", "beta_qty", "repo_income",
)


def _equity_number(value: Any) -> float | None:
    return None if value is None else float(value)


def _equity_quantity(value: Any) -> int | None:
    return None if value is None else int(value)


# 回测报告 payload 落库统一走 zlib 压缩，读出时按魔数判断新旧格式：
# - 新行：zlib 压缩字节流（首字节 0x78）
# - 旧行（升级前写入）：明文 JSON 文本，直接按文本解析
_REPORT_ZLIB_MAGIC = 0x78


def _summary_float(value: Any) -> float | None:
    """列表摘要数值归一化：None / NaN / 非数值 → None，前端据此显示「—」。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _summary_metrics(report: dict[str, Any]) -> tuple[float | None, float | None]:
    """回测列表两列收益的单一口径：总收益取顶层，年化优先 TWR 块。

    与详情页一致：总收益 = ``metrics.total_return``；年化 = ``cashflow_adjusted.annualized_return``
    优先，缺块 / 缺值时回退顶层 ``metrics.annualized_return``（旧报告无 TWR 块）。
    """
    metrics = report.get("metrics")
    if not isinstance(metrics, dict):
        return None, None
    cfa = metrics.get("cashflow_adjusted")
    annualized = None
    if isinstance(cfa, dict):
        annualized = _summary_float(cfa.get("annualized_return"))
    if annualized is None:
        annualized = _summary_float(metrics.get("annualized_return"))
    return annualized, _summary_float(metrics.get("total_return"))


def _summary_rolling_3y(report: dict[str, Any]) -> float | None:
    """列表摘要「当前滚动3年收益」的单一口径：复用共用 TWR 函数取序列末点。

    局部 import 避免 storage 模块加载时拉入 backtest 的重依赖链（backtest→screener→polars）；
    backtest 不依赖 storage，无循环导入。旧报告缺 equity_curve / 窗口不足 3 年返回 None。
    """
    from .backtest import rolling_3y_returns

    equity_curve = report.get("equity_curve")
    if not isinstance(equity_curve, list) or not equity_curve:
        return None
    withdrawals = report.get("withdrawals") if isinstance(report.get("withdrawals"), list) else None
    series = rolling_3y_returns(equity_curve, withdrawals)
    return _summary_float(series[-1]["return_rate"]) if series else None


def _summary_daily_source(report: dict[str, Any]) -> str:
    """列表摘要「日线数据源」：走 ``resolve_daily_source`` 统一判源。

    判定不出时返回空串哨兵：写回列后下次列表不再为它解压 payload
    （读接口再把 NULL / 空串统一映射成 None，前端显示「—」）。
    **不要把 ``quan_parquet`` 之类的适配层标签当源写回**——那正是旧版
    列表数据不准的根因（ths 报告也被标成 quan_parquet）。
    """
    return resolve_daily_source(report) or ""


def _compress_report_payload(text: str) -> bytes:
    """把明文 JSON 文本压缩为 zlib 字节流（供 BLOB 列存储）。"""
    return zlib.compress(text.encode("utf-8"))


def _decompress_report_payload(raw: Any) -> str:
    """把 backtests.payload 还原为明文 JSON 文本。

    兼容旧格式：存量未压缩的明文文本行直接返回；新格式 zlib 字节流解压。
    损坏行（zlib.error / 非 UTF-8）回退为原始文本，避免详情接口直接 500。
    """
    if isinstance(raw, str):
        return raw
    if isinstance(raw, (bytes, bytearray, memoryview)):
        buf = bytes(raw)
        if buf and buf[0] == _REPORT_ZLIB_MAGIC:
            try:
                return zlib.decompress(buf).decode("utf-8")
            except (zlib.error, UnicodeDecodeError):
                # 损坏行：尝试按明文解析（若恰好是文本），否则返回原样交由调用方报错
                try:
                    return buf.decode("utf-8")
                except UnicodeDecodeError:
                    return ""
    return ""


# 订单视为「未结」的状态（与 broker._open_orders 派生口径一致）。
_PAPER_OPEN_STATUSES = ("PENDING", "PARTIALLY_FILLED")


class BacktestPresetNameConflict(ValueError):
    """回测配置预设重名（name UNIQUE / COLLATE NOCASE 冲突）：端点捕获后转 409。"""


def _paper_seq(record_id: str) -> int:
    """从 'O00000001' / 'F00000001' 提取序号；无法解析视为 0（走回填路径）。"""
    try:
        return int(record_id[1:])
    except (ValueError, IndexError):
        return 0


def _load_paper_ledger(connection, account_id: str, table: str) -> list[dict[str, Any]]:
    """读取某账户在追加式账本表里的全部行，按 id（=account_id:seq，序号零填充=数值序）排序。"""
    rows = connection.execute(
        f"SELECT payload FROM {table} WHERE account_id=? ORDER BY id", (account_id,),
    ).fetchall()
    return [json.loads(r["payload"]) for r in rows]


class SQLiteStorage:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        return connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS datasets (
                    id TEXT PRIMARY KEY, created_at TEXT NOT NULL, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS backtests (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, status TEXT NOT NULL,
                    created_at TEXT NOT NULL, payload TEXT NOT NULL,
                    -- 列表摘要冗余列：写入时从 metrics 物化，旧报告由列表读取时按需回填；
                    -- 不进 payload，列表无需解压 / 解析十几 MB 的大报告。
                    annualized_return REAL, total_return REAL
                );
                CREATE TABLE IF NOT EXISTS paper_accounts (
                    id TEXT PRIMARY KEY, updated_at TEXT NOT NULL, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS paper_orders (
                    id TEXT PRIMARY KEY, account_id TEXT NOT NULL, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS paper_trades (
                    id TEXT PRIMARY KEY, account_id TEXT NOT NULL, payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_paper_orders_account ON paper_orders(account_id);
                CREATE INDEX IF NOT EXISTS idx_paper_trades_account ON paper_trades(account_id);
                CREATE TABLE IF NOT EXISTS paper_equity (
                    account_id TEXT NOT NULL, date TEXT NOT NULL, ts TEXT NOT NULL,
                    equity REAL, cash REAL, market_value REAL, beta_value REAL,
                    invested REAL, position_qty INTEGER, beta_qty INTEGER,
                    repo_income REAL NOT NULL DEFAULT 0,
                    source TEXT NOT NULL DEFAULT 'live',
                    PRIMARY KEY (account_id, date, ts)
                );
                CREATE INDEX IF NOT EXISTS idx_paper_equity_account_source
                    ON paper_equity(account_id, source, date);
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS screener_runs (
                    id TEXT PRIMARY KEY, created_at TEXT NOT NULL, as_of TEXT NOT NULL, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS backtest_jobs (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, status TEXT NOT NULL,
                    progress REAL NOT NULL DEFAULT 0, cursor_date TEXT, cursor_index INTEGER,
                    total_days INTEGER, params TEXT NOT NULL, error TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS backtest_checkpoints (
                    job_id TEXT PRIMARY KEY, cursor_date TEXT, cursor_index INTEGER,
                    account_state TEXT NOT NULL, strategy_state TEXT NOT NULL,
                    engine_state TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS users (
                    username TEXT PRIMARY KEY, password_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token TEXT PRIMARY KEY, username TEXT NOT NULL,
                    expires_at TEXT NOT NULL, created_at TEXT NOT NULL
                );
                -- 回测耗时日志：每 (backtest_id, operation) 一行聚合，
                -- count/total_ms/max_ms 无条件累计，slow_samples 存单次超阈慢样本明细（JSON）。
                -- 回测耗时日志：每 (backtest_id, operation) 一行聚合。
                -- backtest_id+operation 唯一（INSERT OR REPLACE 依赖此约束覆盖旧行）。
                CREATE TABLE IF NOT EXISTS backtest_perf_logs (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    backtest_id  TEXT NOT NULL,
                    operation    TEXT NOT NULL,
                    count        INTEGER NOT NULL,
                    total_ms     REAL NOT NULL,
                    max_ms       REAL NOT NULL,
                    slow_samples TEXT,
                    created_at   TEXT NOT NULL,
                    UNIQUE (backtest_id, operation)
                );
                CREATE INDEX IF NOT EXISTS idx_perf_logs_backtest ON backtest_perf_logs(backtest_id, total_ms DESC);
                CREATE INDEX IF NOT EXISTS idx_perf_logs_total    ON backtest_perf_logs(total_ms DESC);
                -- 参数优化：一次优化任务一行。base_params 存请求基线（方法/评分/基线配置/
                -- 参数空间/方法配置 + 服务端注入的 _total_trials 供进度换算），
                -- summary 存 summarize() 产出的结论 JSON（完成后写入）。
                CREATE TABLE IF NOT EXISTS optimization_jobs (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, status TEXT NOT NULL,
                    method TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    base_params TEXT NOT NULL, progress REAL NOT NULL DEFAULT 0,
                    summary TEXT, error TEXT
                );
                -- 参数优化：每个 trial 一行（只落 metrics 摘要 + 收益统计 + 日收益，
                -- 不落完整 equity_curve）。is_oos 标记该行是 OOS 验证跑（holdout /
                -- walk_forward 的 test 段），与同 fold 的 IS 行区分。
                CREATE TABLE IF NOT EXISTS optimization_trials (
                    id TEXT PRIMARY KEY, job_id TEXT NOT NULL,
                    fold_index INTEGER NOT NULL, trial_index INTEGER NOT NULL,
                    params TEXT NOT NULL, metrics TEXT NOT NULL,
                    returns_stats TEXT NOT NULL, daily_returns TEXT NOT NULL,
                    score REAL, is_oos INTEGER NOT NULL DEFAULT 0, error TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_opt_trials_job
                    ON optimization_trials(job_id, fold_index, trial_index);
                -- 回测配置预设：用户命名的「策略参数 + 费率 + 选股阈值」快照。
                -- config_json 不含 6 个费率键（费率单独存 fees_json，界面口径「万分之」）；
                -- initial_cash / 日期 / 账户 / 实验名属于「一次实验」，不进预设。
                -- name 用 COLLATE NOCASE：Alpha / alpha 视为重名（端点转 409）。
                CREATE TABLE IF NOT EXISTS backtest_config_presets (
                    id               TEXT PRIMARY KEY,
                    name             TEXT NOT NULL COLLATE NOCASE UNIQUE,
                    config_json      TEXT NOT NULL,
                    fees_json        TEXT NOT NULL,
                    screener_json    TEXT NOT NULL,
                    source_report_id TEXT,
                    schema_version   INTEGER NOT NULL DEFAULT 1,
                    created_at       TEXT NOT NULL,
                    updated_at       TEXT NOT NULL
                );
            """)
            # 既有库补列（一次性幂等迁移）：多账户批次的结果摘要（逐账户报告 id + 关键指标）。
            for column, definition in (("result", "TEXT"),):
                try:
                    connection.execute(
                        f"ALTER TABLE backtest_jobs ADD COLUMN {column} {definition}"
                    )
                except sqlite3.OperationalError:
                    pass  # 列已存在
            # 回测列表摘要列：旧库补列后值为 NULL，由 query_backtests 按页惰性回填，
            # 不需要一次性解压全量 payload（线上库可能很大）。
            # rolling_3y_return：当前滚动3年收益（TWR），与年化/总收益同机制惰性回填。
            # daily_source：真实日线数据源（quan / ths / universe_db），同样惰性回填。
            for column, definition in (
                ("annualized_return", "REAL"),
                ("total_return", "REAL"),
                ("rolling_3y_return", "REAL"),
                ("daily_source", "TEXT"),
            ):
                try:
                    connection.execute(
                        f"ALTER TABLE backtests ADD COLUMN {column} {definition}"
                    )
                except sqlite3.OperationalError:
                    pass  # 列已存在

            # paper_equity 存量库补列（v4.8.0）：逐日净值快照记录当日逆回购净收益。
            # 先查 PRAGMA table_info 判缺再 ALTER，幂等；旧行默认 0（= 未计提/关闭）。
            paper_equity_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(paper_equity)")
            }
            if "repo_income" not in paper_equity_columns:
                try:
                    connection.execute(
                        "ALTER TABLE paper_equity "
                        "ADD COLUMN repo_income REAL NOT NULL DEFAULT 0"
                    )
                except sqlite3.OperationalError:
                    pass  # 列已存在（并发启动）

            # 回测列表覆盖索引：必须建在补列之后（旧库要先有 rolling_3y_return / daily_source）。
            # backtests 的物理列序是 id,name,status,created_at,**payload**,摘要列——
            # 摘要列排在 payload 这个十几 MB 级的 BLOB 之后，读它们必须顺着溢出页把
            # 整份 payload 拖进来（399 份报告 ≈ 80MB，实测 ~190ms/次）。列表只需要
            # 这 8 个标量列，做成覆盖索引后查询退化为纯索引扫描（实测 ~1ms，
            # 与报告体积无关），彻底绕开 payload 所在的数据页。
            # v2：加 daily_source 后列集变了，旧 idx_backtests_list 已覆盖不到新查询，
            # 必须换名重建（同名 CREATE INDEX IF NOT EXISTS 不会更新已有索引的列定义）。
            connection.execute("DROP INDEX IF EXISTS idx_backtests_list")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_backtests_list_v2 ON backtests("
                "created_at DESC, id, name, status,"
                "annualized_return, total_return, rolling_3y_return, daily_source)"
            )
            self._migrate_daily_source(connection)

    # 存量修复标记：v4.0.4 之前写入的 daily_source 是适配层标签或空哨兵，
    # 列表只能显示 quan_parquet /「—」。一次性按报告自身指纹纠正，之后不再扫描。
    _DAILY_SOURCE_MIGRATION_KEY = "backtests_daily_source_v2_migrated"

    def _migrate_daily_source(self, connection: sqlite3.Connection) -> None:
        """一次性纠正存量报告的 daily_source 摘要列（幂等，标记落 app_settings）。

        只处理 NULL / 空串 / ``quan_parquet`` 三类错误值；判定不出的写空串哨兵，
        与旧逻辑一致（前端显示「—」）。整库解压一次，执行完写标记，后续启动跳过。
        """
        if connection.execute(
            "SELECT 1 FROM app_settings WHERE key=?", (self._DAILY_SOURCE_MIGRATION_KEY,)
        ).fetchone():
            return
        rows = connection.execute(
            "SELECT id,payload FROM backtests"
            " WHERE daily_source IS NULL OR daily_source IN ('','quan_parquet')"
        ).fetchall()
        for row in rows:
            try:
                report = json.loads(_decompress_report_payload(row["payload"]))
            except (ValueError, TypeError, zlib.error):
                continue
            # 判不出也写空串哨兵，清除可能残留的 quan_parquet 错误标签；
            # 前端统一把空串/NULL 映射成「—」，不再误标成 quan。
            source = resolve_daily_source(report) or ""
            connection.execute(
                "UPDATE backtests SET daily_source=? WHERE id=?", (source, row["id"])
            )
        connection.execute(
            "INSERT OR REPLACE INTO app_settings(key,value,updated_at) VALUES(?,?,?)",
            (self._DAILY_SOURCE_MIGRATION_KEY, "1", utc_now()),
        )

    def get_setting(self, key: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO app_settings(key,value,updated_at) VALUES(?,?,?)",
                (key, value, utc_now()),
            )

    def delete_setting(self, key: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute("DELETE FROM app_settings WHERE key=?", (key,))

    def save_dataset(self, dataset: Dataset) -> None:
        payload = json.dumps(dataset.to_dict(include_path=True), ensure_ascii=False)
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO datasets(id,created_at,payload) VALUES(?,?,?)",
                (dataset.id, dataset.created_at, payload),
            )

    def get_dataset(self, dataset_id: str) -> Dataset | None:
        with self._connect() as connection:
            row = connection.execute("SELECT payload FROM datasets WHERE id=?", (dataset_id,)).fetchone()
        return Dataset(**json.loads(row["payload"])) if row else None

    def list_datasets(self) -> list[Dataset]:
        with self._connect() as connection:
            rows = connection.execute("SELECT payload FROM datasets ORDER BY created_at DESC, id").fetchall()
        return [Dataset(**json.loads(row["payload"])) for row in rows]

    def save_backtest(self, report: dict[str, Any]) -> None:
        payload = _compress_report_payload(json.dumps(report, ensure_ascii=False, allow_nan=False))
        annualized, total = _summary_metrics(report)
        rolling_3y = _summary_rolling_3y(report)
        daily_source = _summary_daily_source(report)
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO backtests"
                "(id,name,status,created_at,payload,annualized_return,total_return,"
                "rolling_3y_return,daily_source)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    report["id"], report["name"], report["status"], report["created_at"],
                    sqlite3.Binary(payload), annualized, total, rolling_3y, daily_source,
                ),
            )

    def get_backtest(self, backtest_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute("SELECT payload FROM backtests WHERE id=?", (backtest_id,)).fetchone()
        if row is None:
            return None
        return json.loads(_decompress_report_payload(row["payload"]))

    def query_backtests(
        self, query: str | None = None, page: int = 1, page_size: int = 20
    ) -> dict[str, Any]:
        """回测报告列表：按 Report ID / 名称筛选 + 后台分页 + 轻量指标摘要。

        主查询只读 8 个摘要列，不 SELECT payload、不解析 payload，并走覆盖索引
        idx_backtests_list_v2：payload 在物理行里排在摘要列之前，任何对摘要列的读取
        都会把整份 payload（解压后十几 MB）的溢出页拖进来，这是列表接口 2s 量级
        耗时的根因，覆盖索引把这条路径彻底切断。
        收益列写入时已物化到 backtests 表；旧报告（列值 NULL）只对**当前页**按 id
        单条取 payload 解压一次并回写，翻页逐页消化，避免一次性全库解压。总耗时从
        perf_logs 按当前页 ID 聚合（走 idx_perf_logs_backtest 索引），与耗时分析页
        同一口径。

        ``daily_source``：payload 里有值 → 原样写回；旧报告无该键 → 写空串哨兵
        （下次列表不再为它解压 payload）；返回值统一把 NULL / 空串映射成 None。
        """
        where = ""
        args: list[Any] = []
        text = (query or "").strip()
        if text:
            # 先转义反斜杠，再转义 LIKE 通配符，避免用户输入的 % / _ 被当成通配符。
            escaped = text.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{escaped}%"
            where = " WHERE lower(id) LIKE ? ESCAPE '\\' OR lower(name) LIKE ? ESCAPE '\\'"
            args = [pattern, pattern]
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id,name,status,created_at,annualized_return,total_return,"
                "rolling_3y_return,daily_source"
                f" FROM backtests{where} ORDER BY created_at DESC,id",
                args,
            ).fetchall()
        headers = [
            {
                "id": row["id"], "name": row["name"],
                "status": row["status"], "created_at": row["created_at"],
                "annualized_return": _summary_float(row["annualized_return"]),
                "total_return": _summary_float(row["total_return"]),
                "rolling_3y_return": _summary_float(row["rolling_3y_return"]),
                "daily_source": row["daily_source"],
            }
            for row in rows
        ]
        result = paginate(headers, page=page, page_size=page_size)
        items: list[dict[str, Any]] = result["items"]

        # 旧报告惰性回填：只处理当前页、只对缺值行按 id 取 payload；写库持锁与并发落库互斥。
        missing = [item for item in items
                   if item["annualized_return"] is None or item["total_return"] is None
                   or item["rolling_3y_return"] is None or item["daily_source"] is None]
        if missing:
            ids = [item["id"] for item in missing]
            placeholders = ",".join("?" for _ in ids)
            with self._lock, self._connect() as connection:
                payloads = {
                    row["id"]: row["payload"]
                    for row in connection.execute(
                        f"SELECT id,payload FROM backtests WHERE id IN ({placeholders})", ids,
                    ).fetchall()
                }
                for item in missing:
                    try:
                        report = json.loads(_decompress_report_payload(payloads.get(item["id"])))
                    except (ValueError, TypeError, zlib.error):
                        continue  # 损坏 / 空 payload：保持 None，前端显示「—」
                    annualized, total = _summary_metrics(report)
                    if item["annualized_return"] is None:
                        item["annualized_return"] = annualized
                    if item["total_return"] is None:
                        item["total_return"] = total
                    if item["rolling_3y_return"] is None:
                        item["rolling_3y_return"] = _summary_rolling_3y(report)
                    if item["daily_source"] is None:
                        item["daily_source"] = _summary_daily_source(report)
                    connection.execute(
                        "UPDATE backtests SET annualized_return=?,total_return=?,"
                        "rolling_3y_return=?,daily_source=? WHERE id=?",
                        (item["annualized_return"], item["total_return"],
                         item["rolling_3y_return"], item["daily_source"], item["id"]),
                    )

        # 总耗时：按当前页 ID 一次聚合，缺埋点的旧报告映射不到，保持 None。
        perf_total: dict[str, float] = {}
        if items:
            placeholders = ",".join("?" for _ in items)
            with self._connect() as connection:
                perf_rows = connection.execute(
                    f"SELECT backtest_id, SUM(total_ms) AS ms FROM backtest_perf_logs"
                    f" WHERE backtest_id IN ({placeholders}) GROUP BY backtest_id",
                    [item["id"] for item in items],
                ).fetchall()
            perf_total = {row["backtest_id"]: float(row["ms"] or 0.0) for row in perf_rows}
        for item in items:
            item["perf_total_ms"] = perf_total.get(item["id"])
            # NULL（未回填/损坏 payload）与空串哨兵（旧报告无该键）统一映射成 None，
            # 前端按「—」显示，不区分两种内部状态。
            item["daily_source"] = str(item["daily_source"] or "").strip() or None
        return result

    def delete_backtest(self, backtest_id: str) -> bool:
        """删除回测报告，并级联清理同 ID 的后台任务与断点。

        报告 payload 本身已包含成交 / 委托 / 轮次 / 事件 / 换票轨迹，删行即一并清除；
        数据集、选股运行记录、模拟账户属于共享资源，不在此处删除。
        """
        with self._lock, self._connect() as connection:
            cursor = connection.execute("DELETE FROM backtests WHERE id=?", (backtest_id,))
            connection.execute("DELETE FROM backtest_checkpoints WHERE job_id=?", (backtest_id,))
            connection.execute("DELETE FROM backtest_jobs WHERE id=?", (backtest_id,))
            connection.execute("DELETE FROM backtest_perf_logs WHERE backtest_id=?", (backtest_id,))
        return cursor.rowcount > 0

    def delete_backtests(self, ids: list[str]) -> int:
        """批量删除回测报告，并级联清理同 ID 的后台任务与断点。返回实际删除的报告数。

        批次作业逐账户报告没有自己的 job_id 关联，删除批次时靠 result.accounts 里
        的报告 id 一次性清掉。单事务内先删报告行（记 rowcount），再按同 id 清
        checkpoints 与 jobs，全程持锁，避免与并发写入交错。空 ids 直接返回 0。
        """
        ids = [str(i) for i in (ids or []) if i]
        if not ids:
            return 0
        placeholders = ", ".join("?" for _ in ids)
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                f"DELETE FROM backtests WHERE id IN ({placeholders})", ids,
            )
            deleted = cursor.rowcount
            connection.execute(
                f"DELETE FROM backtest_checkpoints WHERE job_id IN ({placeholders})", ids,
            )
            connection.execute(
                f"DELETE FROM backtest_jobs WHERE id IN ({placeholders})", ids,
            )
            connection.execute(
                f"DELETE FROM backtest_perf_logs WHERE backtest_id IN ({placeholders})", ids,
            )
        return deleted

    def rename_backtest(self, backtest_id: str, new_name: str) -> bool:
        """重命名回测报告：同步更新 name 摘要列与 payload 里的 name 字段。

        列表搜索按 name 列过滤，详情端点按 payload 下发，两者必须一致，否则会出现
        「列表已改名、详情还是旧名」的割裂。payload 单份可能十几 MB，这里只改一个字段，
        仍需整体读改写；改名是低频操作，可接受。
        """
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM backtests WHERE id=?", (backtest_id,),
            ).fetchone()
            if row is None:
                return False
            payload = json.loads(_decompress_report_payload(row["payload"]))
            payload["name"] = new_name
            connection.execute(
                "UPDATE backtests SET name=?, payload=? WHERE id=?",
                (new_name, sqlite3.Binary(_compress_report_payload(
                    json.dumps(payload, ensure_ascii=False, allow_nan=False))), backtest_id),
            )
        return True

    # ------------------------------------------------------------------
    # 回测配置预设：具名保存「策略参数 + 费率 + 选股阈值」
    # ------------------------------------------------------------------
    @staticmethod
    def _preset_from_row(row: sqlite3.Row) -> dict[str, Any]:
        """预设行 → dict；三列 JSON 在存储层解析，调用方只处理结构化数据。"""
        return {
            "id": str(row["id"]),
            "name": str(row["name"]),
            "config": json.loads(row["config_json"]),
            "fees": json.loads(row["fees_json"]),
            "screener": json.loads(row["screener_json"]),
            "source_report_id": row["source_report_id"],
            "schema_version": int(row["schema_version"] or 1),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def save_backtest_config_preset(self, preset: dict[str, Any]) -> None:
        """新建一条配置预设；重名抛 :class:`BacktestPresetNameConflict`。"""
        with self._lock, self._connect() as connection:
            try:
                connection.execute(
                    "INSERT INTO backtest_config_presets("
                    "id,name,config_json,fees_json,screener_json,"
                    "source_report_id,schema_version,created_at,updated_at"
                    ") VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        preset["id"], preset["name"],
                        json.dumps(preset.get("config") or {}, ensure_ascii=False),
                        json.dumps(preset.get("fees") or {}, ensure_ascii=False),
                        json.dumps(preset.get("screener") or {}, ensure_ascii=False),
                        preset.get("source_report_id"),
                        int(preset.get("schema_version") or 1),
                        preset["created_at"], preset["updated_at"],
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise BacktestPresetNameConflict(f"配置名称已存在: {preset['name']}") from exc

    def get_backtest_config_preset(self, preset_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM backtest_config_presets WHERE id=?", (preset_id,),
            ).fetchone()
        return self._preset_from_row(row) if row else None

    def list_backtest_config_presets(self) -> list[dict[str, Any]]:
        """全部预设，最近更新的在前。

        同一秒内创建的预设 updated_at 相同，用 rowid DESC 兜底：后插入的（更新的）
        排前面，保证列表顺序稳定可预期。
        """
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM backtest_config_presets ORDER BY updated_at DESC, rowid DESC"
            ).fetchall()
        return [self._preset_from_row(row) for row in rows]

    def count_backtest_config_presets(self) -> int:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS total FROM backtest_config_presets"
            ).fetchone()
        return int(row["total"] or 0) if row else 0

    def update_backtest_config_preset(self, preset_id: str, preset: dict[str, Any]) -> bool:
        """整套覆盖（PUT）：id/created_at 由调用方保持，这里只写可变列。"""
        with self._lock, self._connect() as connection:
            try:
                cursor = connection.execute(
                    "UPDATE backtest_config_presets SET "
                    "name=?,config_json=?,fees_json=?,screener_json=?,"
                    "source_report_id=?,schema_version=?,updated_at=? WHERE id=?",
                    (
                        preset["name"],
                        json.dumps(preset.get("config") or {}, ensure_ascii=False),
                        json.dumps(preset.get("fees") or {}, ensure_ascii=False),
                        json.dumps(preset.get("screener") or {}, ensure_ascii=False),
                        preset.get("source_report_id"),
                        int(preset.get("schema_version") or 1),
                        preset["updated_at"], preset_id,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise BacktestPresetNameConflict(f"配置名称已存在: {preset['name']}") from exc
        return cursor.rowcount > 0

    def rename_backtest_config_preset(self, preset_id: str, new_name: str) -> bool:
        """仅改名（PATCH）；重名抛 :class:`BacktestPresetNameConflict`。"""
        with self._lock, self._connect() as connection:
            try:
                cursor = connection.execute(
                    "UPDATE backtest_config_presets SET name=?, updated_at=? WHERE id=?",
                    (new_name, utc_now(), preset_id),
                )
            except sqlite3.IntegrityError as exc:
                raise BacktestPresetNameConflict(f"配置名称已存在: {new_name}") from exc
        return cursor.rowcount > 0

    def delete_backtest_config_preset(self, preset_id: str) -> bool:
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM backtest_config_presets WHERE id=?", (preset_id,),
            )
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # 回测耗时日志：每 (backtest_id, operation) 一行聚合 + 慢样本 JSON
    # ------------------------------------------------------------------
    def save_perf_logs(self, backtest_id: str, timings: dict) -> int:
        """把引擎 drain() 出的耗时聚合逐 operation 落一行。

        入参口径见 perf_timing.PerfTimingsCollector.drain()：
        ``{operation: {count, total_seconds, max_seconds, slow_samples: [{seconds, detail}]}}``。
        每回测每 operation 唯一，用 INSERT OR REPLACE 覆盖旧行（重跑同 id 报告时刷新）。
        慢样本由引擎按阈值采集后整体入库；存储层再做一次基本清洗（剔除缺 seconds /
        非正值的脏样本），避免坏数据破坏前端展示。持锁写入，与并发报告落库/删除互不交错。
        返回写入行数。
        """
        if not timings:
            return 0
        now = utc_now()
        rows: list[tuple] = []
        for operation, stats in timings.items():
            count = int(stats.get("count", 0) or 0)
            total_ms = float(stats.get("total_seconds", 0.0) or 0.0) * 1000.0
            max_ms = float(stats.get("max_seconds", 0.0) or 0.0) * 1000.0
            if count <= 0 and total_ms <= 0:
                continue
            samples = stats.get("slow_samples") or []
            filtered = []
            for sample in samples:
                seconds = sample.get("seconds")
                if seconds is None:
                    continue
                try:
                    if float(seconds) < 0:
                        continue
                except (TypeError, ValueError):
                    continue
                filtered.append(sample)
            rows.append((
                backtest_id, operation, count, total_ms, max_ms,
                json.dumps(filtered, ensure_ascii=False, allow_nan=False) if filtered else None,
                now,
            ))
        if not rows:
            return 0
        with self._lock, self._connect() as connection:
            connection.executemany(
                "INSERT OR REPLACE INTO backtest_perf_logs"
                "(backtest_id,operation,count,total_ms,max_ms,slow_samples,created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                rows,
            )
        return len(rows)

    def list_perf_logs(self, backtest_id: str) -> list[dict[str, Any]]:
        """按 total_ms 降序读回某回测的全部耗时行；slow_samples 反序列化回 list。"""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT operation, count, total_ms, max_ms, slow_samples"
                " FROM backtest_perf_logs WHERE backtest_id=? ORDER BY total_ms DESC",
                (backtest_id,),
            ).fetchall()
        logs: list[dict[str, Any]] = []
        for row in rows:
            samples_raw = row["slow_samples"]
            try:
                samples = json.loads(samples_raw) if samples_raw else []
            except (ValueError, TypeError):
                samples = []
            logs.append({
                "operation": row["operation"],
                "count": int(row["count"]),
                "total_ms": float(row["total_ms"]),
                "max_ms": float(row["max_ms"]),
                "slow_samples": samples,
            })
        return logs

    def save_paper(self, state: dict[str, Any]) -> None:
        """增量持久化模拟账户：紧凑快照 + 追加式账本。

        ``paper_accounts.payload`` 只存紧凑快照（不含 orders/trades）+ 水印字段；
        orders/trades 以追加方式写入 ``paper_orders`` / ``paper_trades``：
        - 新订单/新成交：``INSERT OR IGNORE``（只写新行，不重写历史）；
        - 订单状态变化（开单→成交/撤单/拒绝、``sequence_counted`` 变更）：幂等 upsert，
          通过「当前开单 id ∪ 上周期开单 id ∪ 本周期新成交对应 order_id」精确圈定。

        旧格式 payload（含全量 orders/trades、无水印字段）首次保存时水印默认 1，触发一次
        全量回填，之后转增量，自愈。读取端 get_paper/latest_paper/list_paper 统一合并。
        """
        account_id = state["id"]
        orders = list(state.get("orders", []))
        trades = list(state.get("trades", []))
        snapshot = {k: v for k, v in state.items() if k not in ("orders", "trades")}

        with self._lock, self._connect() as connection:
            old_row = connection.execute(
                "SELECT payload FROM paper_accounts WHERE id=?", (account_id,),
            ).fetchone()
            old = json.loads(old_row["payload"]) if old_row else {}

            old_order_seq = int(old.get("_persisted_order_seq", 1))
            old_fill_seq = int(old.get("_persisted_fill_seq", 1))
            old_open_ids = set(old.get("_persisted_open_order_ids", []))

            new_orders = [o for o in orders if _paper_seq(o["id"]) >= old_order_seq]
            new_trades = [t for t in trades if _paper_seq(t["id"]) >= old_fill_seq]

            open_ids = {o["id"] for o in orders if o.get("status") in _PAPER_OPEN_STATUSES}
            changed_ids = open_ids | old_open_ids | {t["order_id"] for t in new_trades}
            orders_by_id = {o["id"]: o for o in orders}

            snapshot["_persisted_order_seq"] = int(state.get("_next_order_number", len(orders) + 1))
            snapshot["_persisted_fill_seq"] = int(state.get("_next_fill_number", len(trades) + 1))
            snapshot["_persisted_open_order_ids"] = sorted(open_ids)

            connection.execute(
                "INSERT OR REPLACE INTO paper_accounts(id,updated_at,payload) VALUES(?,?,?)",
                (account_id, utc_now(), json.dumps(snapshot, ensure_ascii=False, allow_nan=False)),
            )
            # 新订单：只插新行（幂等，不重写历史）。
            connection.executemany(
                "INSERT OR IGNORE INTO paper_orders(id,account_id,payload) VALUES(?,?,?)",
                [
                    (f"{account_id}:{o['id']}", account_id, json.dumps(o, ensure_ascii=False))
                    for o in new_orders
                ],
            )
            # 状态变化单：幂等 upsert（覆盖 status/filled_quantity/avg_fill_price/sequence_counted）。
            connection.executemany(
                "INSERT OR REPLACE INTO paper_orders(id,account_id,payload) VALUES(?,?,?)",
                [
                    (f"{account_id}:{o_id}", account_id, json.dumps(orders_by_id[o_id], ensure_ascii=False))
                    for o_id in sorted(changed_ids) if o_id in orders_by_id
                ],
            )
            # 新成交：只插新行（成交不可变）。
            connection.executemany(
                "INSERT OR IGNORE INTO paper_trades(id,account_id,payload) VALUES(?,?,?)",
                [
                    (f"{account_id}:{t['id']}", account_id, json.dumps(t, ensure_ascii=False))
                    for t in new_trades
                ],
            )

    @staticmethod
    def _paper_merge_snapshot(connection, snapshot: dict[str, Any]) -> dict[str, Any]:
        """把紧凑快照从账本表合并出完整账户 dict（供 get_paper/list_paper/latest_paper）。

        旧格式快照（本身含 orders/trades，未迁移）原样返回，不做二次合并，避免重复。
        """
        if "orders" in snapshot or "trades" in snapshot:
            return snapshot
        account_id = snapshot["id"]
        snapshot["orders"] = _load_paper_ledger(connection, account_id, "paper_orders")
        snapshot["trades"] = _load_paper_ledger(connection, account_id, "paper_trades")
        return snapshot

    def get_paper(self, account_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute("SELECT payload FROM paper_accounts WHERE id=?", (account_id,)).fetchone()
            if row is None:
                return None
            return self._paper_merge_snapshot(connection, json.loads(row["payload"]))

    def latest_paper(self) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM paper_accounts ORDER BY updated_at DESC,id DESC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            return self._paper_merge_snapshot(connection, json.loads(row["payload"]))

    def list_paper(self) -> list[dict[str, Any]]:
        """全部模拟账户（后端定时器据此驱动所有开启自动策略的账户）。"""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT payload FROM paper_accounts ORDER BY updated_at DESC,id DESC"
            ).fetchall()
            return [self._paper_merge_snapshot(connection, json.loads(row["payload"])) for row in rows]

    # -- 模拟盘逐日/逐笔净值快照 ------------------------------------------
    # paper_accounts 只存「当前状态」，会被每次 save_paper 覆盖；逐日净值必须独立
    # 落库才能算 max_drawdown/sharpe/volatility/…。越早开始积累越好（历史不可回补）。

    @staticmethod
    def _check_equity_source(source: str) -> str:
        if source not in PAPER_EQUITY_SOURCES:
            raise ValueError(
                f"未知的净值来源: {source}（仅支持 {'/'.join(PAPER_EQUITY_SOURCES)}）"
            )
        return source

    def save_paper_equity(
        self, account_id: str, row: dict[str, Any], source: str = "live",
    ) -> None:
        """写入一条权益快照（同一 ``(account_id, date, ts)`` 幂等覆盖）。

        ``row`` 至少给 ``date`` / ``ts``，其余字段与回测 ``equity_curve`` 同名；
        缺失的数值列存 NULL。``source`` 区分实时（live）与缓存回放（replay）。
        """
        self._check_equity_source(source)
        day = str(row.get("date") or "")
        ts = str(row.get("ts") or "")
        if not day or not ts:
            raise ValueError("净值快照必须包含 date 与 ts")
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO paper_equity("
                "account_id,date,ts,equity,cash,market_value,beta_value,invested,"
                "position_qty,beta_qty,repo_income,source) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    account_id, day, ts,
                    _equity_number(row.get("equity")),
                    _equity_number(row.get("cash")),
                    _equity_number(row.get("market_value")),
                    _equity_number(row.get("beta_value")),
                    _equity_number(row.get("invested")),
                    _equity_quantity(row.get("position_qty")),
                    _equity_quantity(row.get("beta_qty")),
                    # 列 NOT NULL DEFAULT 0：缺省/None 一律按 0（未计提）落库。
                    float(row.get("repo_income") or 0.0),
                    source,
                ),
            )

    def list_paper_equity(
        self, account_id: str, source: str = "live",
        start: str | None = None, end: str | None = None,
    ) -> list[dict[str, Any]]:
        """逐笔快照（按 date,ts 升序）；``start``/``end`` 为交易日闭区间（YYYY-MM-DD）。"""
        self._check_equity_source(source)
        clauses = ["account_id=?", "source=?"]
        args: list[Any] = [account_id, source]
        if start:
            clauses.append("date>=?")
            args.append(str(start)[:10])
        if end:
            clauses.append("date<=?")
            args.append(str(end)[:10])
        query = (
            "SELECT " + ",".join(PAPER_EQUITY_FIELDS) + " FROM paper_equity "
            "WHERE " + " AND ".join(clauses) + " ORDER BY date ASC, ts ASC"
        )
        with self._connect() as connection:
            rows = connection.execute(query, args).fetchall()
        return [{field: row[field] for field in PAPER_EQUITY_FIELDS} for row in rows]

    def list_paper_equity_daily(
        self, account_id: str, source: str = "live",
        start: str | None = None, end: str | None = None,
    ) -> list[dict[str, Any]]:
        """每交易日只取当日最后一条（ts 最大）——下游指标/曲线默认用这个口径。

        跨日首条不补齐：曲线连续性（如停牌/未 tick 日）由消费方按需 forward-fill。
        """
        by_date: dict[str, dict[str, Any]] = {}
        for row in self.list_paper_equity(account_id, source=source, start=start, end=end):
            by_date[row["date"]] = row
        return list(by_date.values())

    def paper_equity_coverage(self, account_id: str, source: str = "live") -> dict[str, Any]:
        """该账户在某来源下已落库的覆盖区间（按交易日）：``{start,end,count}``。

        无数据时 ``start``/``end`` 为 None、``count`` 为 0；前端可据此标注
        「自 YYYY-MM-DD 起，样本 N 天」。区间不受查询 start/end 过滤影响。
        """
        self._check_equity_source(source)
        with self._connect() as connection:
            row = connection.execute(
                "SELECT MIN(date) AS start, MAX(date) AS end, COUNT(DISTINCT date) AS count "
                "FROM paper_equity WHERE account_id=? AND source=?",
                (account_id, source),
            ).fetchone()
        return {
            "start": row["start"] if row else None,
            "end": row["end"] if row else None,
            "count": int(row["count"] or 0) if row else 0,
        }

    def delete_paper_equity(self, account_id: str) -> int:
        """删除某账户的全部净值快照（live + replay），返回删除行数。

        ``POST /reset`` 用它清空旧序列：reset 是「重开账户」（同一 account_id、
        初始资金归位），保留旧行会让净值曲线从旧权益跳回初始资金，max_drawdown/
        sharpe/TWR 等全部失真；旧净值对当前账户无意义，历史不保留可接受。
        """
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM paper_equity WHERE account_id=?", (account_id,),
            )
        return cursor.rowcount

    def delete_paper_ledger(self, account_id: str) -> dict[str, int]:
        """删除某账户的追加式交易账本（``paper_orders`` + ``paper_trades``）。

        两张表都是只追加的明细账本，不在 ``paper_accounts.payload`` 里（读取端
        ``get_paper``/``list_paper``/``latest_paper`` 会把它们 merge 回账户）。
        ``POST /reset`` 必须连账本一起清：reset 是「重开账户」，旧订单/成交/轮次
        （轮次由成交流水读时重建）对新账户无意义；且新账户单号从 1 重新开始，
        旧行主键 ``f"{account_id}:{order_id}"`` 还在会让 ``save_paper`` 的
        ``INSERT OR IGNORE`` 静默吞掉重置后的同号新单。

        两条 DELETE 在同一事务里执行（``with self._connect()`` 退出时提交），
        避免只删一半留下半套账本。参数 ``account_id``：账户 id（不存在也不报错）。
        返回 ``{"orders": 删除行数, "trades": 删除行数}``；无记录时两项均为 0。
        """
        with self._lock, self._connect() as connection:
            orders = connection.execute(
                "DELETE FROM paper_orders WHERE account_id=?", (account_id,),
            ).rowcount
            trades = connection.execute(
                "DELETE FROM paper_trades WHERE account_id=?", (account_id,),
            ).rowcount
        return {"orders": orders, "trades": trades}

    def save_screener_run(self, payload: dict[str, Any]) -> None:
        """保存一次完整的选股结果（payload 即 ScreeningResult.to_dict()）。"""
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO screener_runs(id,created_at,as_of,payload) VALUES(?,?,?,?)",
                (
                    payload["id"], payload["created_at"],
                    payload.get("as_of") or "", body,
                ),
            )

    def get_screener_run(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM screener_runs WHERE id=?", (run_id,)
            ).fetchone()
        return json.loads(row["payload"]) if row else None

    def list_screener_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        """历史运行摘要，供列表页使用，不返回整份候选池。"""
        limit = max(1, int(limit))
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id,created_at,as_of,payload FROM screener_runs "
                "ORDER BY created_at DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        summaries: list[dict[str, Any]] = []
        for row in rows:
            payload = json.loads(row["payload"])
            gate = payload.get("gate") or {}
            eligible = payload.get("eligible") or []
            first = payload.get("first") or (eligible[0] if eligible else None)
            summaries.append({
                "id": row["id"],
                "created_at": row["created_at"],
                "as_of": row["as_of"],
                "gate_open": gate.get("open"),
                "eligible_count": len(eligible),
                "first": (
                    {
                        "code": first.get("code"),
                        "name": first.get("name"),
                        "chg20d": first.get("chg20d"),
                    } if isinstance(first, dict) else None
                ),
            })
        return summaries

    def delete_screener_run(self, run_id: str) -> bool:
        with self._lock, self._connect() as connection:
            cursor = connection.execute("DELETE FROM screener_runs WHERE id=?", (run_id,))
        return cursor.rowcount > 0

    # -- 回测后台任务 / 断点续传 ------------------------------------------

    def create_job(self, job: dict[str, Any]) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO backtest_jobs(id,name,status,progress,cursor_date,cursor_index,"
                "total_days,params,error,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    job["id"], job["name"], job["status"], job.get("progress", 0.0),
                    job.get("cursor_date"), job.get("cursor_index"), job.get("total_days"),
                    json.dumps(job.get("params", {}), ensure_ascii=False),
                    job.get("error"), job["created_at"], job["updated_at"],
                ),
            )

    def update_job(
        self, job_id: str, *, status: str | None = None, progress: float | None = None,
        cursor_date: str | None = None, cursor_index: int | None = None,
        total_days: int | None = None, error: str | None = None,
        result: dict[str, Any] | None = None,
    ) -> None:
        fields = ["updated_at"]
        values: list[Any] = [utc_now()]
        # 其它列沿用「None 即未传、跳过」的约定（避免把已有值抹成 NULL 撞 NOT NULL 约束）。
        for column, value in (
            ("status", status), ("progress", progress), ("cursor_date", cursor_date),
            ("cursor_index", cursor_index), ("total_days", total_days),
        ):
            if value is not None:
                fields.append(column)
                values.append(value)
        # error 例外：必须支持显式清空。resume 续跑时要写 NULL 抹掉中断时落库的错误文案，
        # 若沿用上面的「None 即跳过」，error=None 会被当成没传、永远清不掉，前端点「继续」
        # 后红字提示一路残留（2026-11-24 实测踩坑）。这里始终写入（有文案写文案，None 写 NULL）。
        fields.append("error")
        values.append(error)
        # 批次结果摘要：多账户作业完成后写入（逐账户报告 id + 关键指标），供前端展示批次对比。
        # 沿用「None 即跳过」——只有 on_complete 明确传入时才写。
        if result is not None:
            fields.append("result")
            values.append(json.dumps(result, ensure_ascii=False, allow_nan=False))
        placeholders = ", ".join(f"{name}=?" for name in fields)
        values.append(job_id)
        with self._lock, self._connect() as connection:
            connection.execute(f"UPDATE backtest_jobs SET {placeholders} WHERE id=?", values)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM backtest_jobs WHERE id=?", (job_id,)).fetchone()
        return self._job_from_row(row) if row else None

    def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, int(limit))
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM backtest_jobs ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._job_from_row(row) for row in rows]

    def list_jobs_by_status(self, status: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM backtest_jobs WHERE status=? ORDER BY created_at DESC, id DESC",
                (status,),
            ).fetchall()
        return [self._job_from_row(row) for row in rows]

    @staticmethod
    def _job_from_row(row: sqlite3.Row) -> dict[str, Any]:
        # result 是后补列（见 _initialize 的 ALTER TABLE）：老库尚未迁移时按缺失处理。
        keys = set(row.keys())
        raw_result = row["result"] if "result" in keys else None
        return {
            "id": row["id"], "name": row["name"], "status": row["status"],
            "progress": row["progress"], "cursor_date": row["cursor_date"],
            "cursor_index": row["cursor_index"], "total_days": row["total_days"],
            "params": json.loads(row["params"]), "error": row["error"],
            "result": json.loads(raw_result) if raw_result else None,
            "created_at": row["created_at"], "updated_at": row["updated_at"],
        }

    def save_checkpoint(
        self, job_id: str, cursor_date: str | None, cursor_index: int,
        account_state: dict[str, Any], strategy_state: dict[str, Any],
        engine_state: dict[str, Any],
    ) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO backtest_checkpoints(job_id,cursor_date,cursor_index,"
                "account_state,strategy_state,engine_state,updated_at) VALUES(?,?,?,?,?,?,?)",
                (
                    job_id, cursor_date, cursor_index,
                    json.dumps(account_state, ensure_ascii=False, allow_nan=False),
                    json.dumps(strategy_state, ensure_ascii=False, allow_nan=False),
                    json.dumps(engine_state, ensure_ascii=False, allow_nan=False),
                    utc_now(),
                ),
            )

    def get_checkpoint(self, job_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM backtest_checkpoints WHERE job_id=?", (job_id,)
            ).fetchone()
        if not row:
            return None
        return {
            "job_id": row["job_id"], "cursor_date": row["cursor_date"],
            "cursor_index": row["cursor_index"],
            "account_state": json.loads(row["account_state"]),
            "strategy_state": json.loads(row["strategy_state"]),
            "engine_state": json.loads(row["engine_state"]),
            "updated_at": row["updated_at"],
        }

    def delete_checkpoint(self, job_id: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute("DELETE FROM backtest_checkpoints WHERE job_id=?", (job_id,))

    def delete_job(self, job_id: str) -> None:
        """删除一条后台作业行（「放弃」用）。调用方负责只对终态作业调用。

        同时按同 id 级联清理耗时日志：单账户作业的 report id = job_id，这里一并删掉；
        多账户批次作业的逐账户报告 id 与 job_id 不同，其 perf_logs 由 delete_backtests
        的 IN 批删覆盖，不经此路径。
        """
        with self._lock, self._connect() as connection:
            connection.execute("DELETE FROM backtest_jobs WHERE id=?", (job_id,))
            connection.execute("DELETE FROM backtest_perf_logs WHERE backtest_id=?", (job_id,))

    # -- 参数优化：任务与 trial ---------------------------------------------

    def save_optimization_job(self, job: dict[str, Any]) -> None:
        """写入一条优化任务（INSERT OR REPLACE，同 id 幂等覆盖）。"""
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO optimization_jobs(id,name,status,method,created_at,"
                "updated_at,base_params,progress,summary,error) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    job["id"], job["name"], job["status"], job["method"],
                    job["created_at"], job["updated_at"],
                    json.dumps(job.get("base_params") or {}, ensure_ascii=False),
                    float(job.get("progress") or 0.0),
                    json.dumps(job["summary"], ensure_ascii=False) if job.get("summary") else None,
                    job.get("error"),
                ),
            )

    def update_optimization_job(
        self, job_id: str, *, status: str | None = None, progress: float | None = None,
        summary: dict[str, Any] | None = None, error: str | None = None,
    ) -> None:
        """更新优化任务（None = 未传跳过；error 例外：始终写入，支持显式清空）。"""
        fields = ["updated_at"]
        values: list[Any] = [utc_now()]
        for column, value in (("status", status), ("progress", progress)):
            if value is not None:
                fields.append(column)
                values.append(value)
        if summary is not None:
            fields.append("summary")
            values.append(json.dumps(summary, ensure_ascii=False))
        fields.append("error")
        values.append(error)
        placeholders = ", ".join(f"{name}=?" for name in fields)
        values.append(job_id)
        with self._lock, self._connect() as connection:
            connection.execute(
                f"UPDATE optimization_jobs SET {placeholders} WHERE id=?", values,
            )

    def get_optimization_job(self, job_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM optimization_jobs WHERE id=?", (job_id,)
            ).fetchone()
        return self._optimization_job_from_row(row) if row else None

    def list_optimization_jobs(self) -> list[dict[str, Any]]:
        """全部优化任务（新建在前）；分页由端点统一走 paginate。"""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM optimization_jobs ORDER BY created_at DESC, id DESC"
            ).fetchall()
        return [self._optimization_job_from_row(row) for row in rows]

    def list_optimization_jobs_by_status(self, status: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM optimization_jobs WHERE status=? ORDER BY created_at DESC, id DESC",
                (status,),
            ).fetchall()
        return [self._optimization_job_from_row(row) for row in rows]

    @staticmethod
    def _optimization_job_from_row(row: sqlite3.Row) -> dict[str, Any]:
        raw_summary = row["summary"]
        return {
            "id": row["id"], "name": row["name"], "status": row["status"],
            "method": row["method"], "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "base_params": json.loads(row["base_params"]) if row["base_params"] else {},
            "progress": row["progress"],
            "summary": json.loads(raw_summary) if raw_summary else None,
            "error": row["error"],
        }

    def save_optimization_trial(self, trial: dict[str, Any]) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO optimization_trials(id,job_id,fold_index,trial_index,"
                "params,metrics,returns_stats,daily_returns,score,is_oos,error,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    trial["id"], trial["job_id"], int(trial["fold_index"]),
                    int(trial["trial_index"]),
                    json.dumps(trial.get("params") or {}, ensure_ascii=False),
                    json.dumps(trial.get("metrics") or {}, ensure_ascii=False),
                    json.dumps(trial.get("returns_stats") or {}, ensure_ascii=False),
                    json.dumps(trial.get("daily_returns") or [], ensure_ascii=False),
                    trial.get("score"), 1 if trial.get("is_oos") else 0,
                    trial.get("error"), trial["created_at"],
                ),
            )

    def list_optimization_trials(
        self, job_id: str, fold_index: int | None = None,
    ) -> list[dict[str, Any]]:
        """按 (fold_index, trial_index) 升序取某任务的 trial（可选只取某折）。"""
        sql = "SELECT * FROM optimization_trials WHERE job_id=?"
        params: list[Any] = [job_id]
        if fold_index is not None:
            sql += " AND fold_index=?"
            params.append(int(fold_index))
        sql += " ORDER BY fold_index ASC, trial_index ASC"
        with self._connect() as connection:
            rows = connection.execute(sql, params).fetchall()
        return [self._optimization_trial_from_row(row) for row in rows]

    @staticmethod
    def _optimization_trial_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"], "job_id": row["job_id"],
            "fold_index": row["fold_index"], "trial_index": row["trial_index"],
            "params": json.loads(row["params"]) if row["params"] else {},
            "metrics": json.loads(row["metrics"]) if row["metrics"] else {},
            "returns_stats": json.loads(row["returns_stats"]) if row["returns_stats"] else {},
            "daily_returns": json.loads(row["daily_returns"]) if row["daily_returns"] else [],
            "score": row["score"], "is_oos": bool(row["is_oos"]),
            "error": row["error"], "created_at": row["created_at"],
        }

    def delete_optimization_job(self, job_id: str) -> bool:
        """删除优化任务及其全部 trial（trial 随任务一起删，避免孤儿行）。"""
        with self._lock, self._connect() as connection:
            connection.execute("DELETE FROM optimization_trials WHERE job_id=?", (job_id,))
            cursor = connection.execute("DELETE FROM optimization_jobs WHERE id=?", (job_id,))
        return cursor.rowcount > 0

    def find_paper_by_order(self, order_id: str, account_id: str) -> dict[str, Any] | None:
        """按 (account_id, order_id) 精确定位账户。

        本地单号（如 O00000001）在每个账户内都从 1 开始，不能用无账户限定的
        LIMIT 1 猜归属，否则撤单会落到别的账户上。
        """
        with self._connect() as connection:
            row = connection.execute(
                "SELECT account_id FROM paper_orders "
                "WHERE account_id=? AND (id=? OR json_extract(payload, '$.id')=?) LIMIT 1",
                (account_id, f"{account_id}:{order_id}", order_id),
            ).fetchone()
        return self.get_paper(row["account_id"]) if row else None

    # ------------------------------------------------------------------
    # 应用级登录：用户 / 会话持久化（替代 nginx HTTP Basic 认证）
    # ------------------------------------------------------------------
    def count_users(self) -> int:
        with self._connect() as connection:
            row = connection.execute("SELECT COUNT(*) AS n FROM users").fetchone()
        return int(row["n"]) if row else 0

    def create_user(self, username: str, password_hash: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO users(username,password_hash,created_at) VALUES(?,?,?)",
                (username, password_hash, utc_now()),
            )

    def get_user(self, username: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT username,password_hash,created_at FROM users WHERE username=?",
                (username,),
            ).fetchone()
        if row is None:
            return None
        return {
            "username": row["username"],
            "password_hash": row["password_hash"],
            "created_at": row["created_at"],
        }

    def create_session(self, username: str, expires_at: str) -> str:
        """新建一条会话并返回令牌；过期时间由调用方按 remember/默认口径算好传入。"""
        from .auth import new_token

        token = new_token()
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO sessions(token,username,expires_at,created_at) VALUES(?,?,?,?)",
                (token, username, expires_at, utc_now()),
            )
        return token

    def get_session_username(self, token: str) -> str | None:
        """返回令牌对应用户名；令牌不存在或已过期返回 None（过期会话顺手清掉）。"""
        if not token:
            return None
        with self._connect() as connection:
            row = connection.execute(
                "SELECT username,expires_at FROM sessions WHERE token=?", (token,)
            ).fetchone()
        if row is None:
            return None
        if str(row["expires_at"]) <= utc_now():
            self.delete_session(token)
            return None
        return row["username"]

    def delete_session(self, token: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute("DELETE FROM sessions WHERE token=?", (token,))

    def change_password(self, username: str, password_hash: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "UPDATE users SET password_hash=? WHERE username=?",
                (password_hash, username),
            )

    def purge_expired_sessions(self) -> int:
        """清理已过期的会话行，返回删除条数（进程启动时调用，避免表无限膨胀）。"""
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM sessions WHERE expires_at <= ?", (utc_now(),)
            )
        return cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
