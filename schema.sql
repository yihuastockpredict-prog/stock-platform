-- 预测存档与回测：数据结构 (SQLite，可直接迁移到 PostgreSQL)
-- 核心原则：预测只能新增，不能修改或删除；结果单独记录。

PRAGMA foreign_keys = ON;

-- 1. 预测表（只增不改）
CREATE TABLE predictions (
  id             INTEGER PRIMARY KEY,
  ticker         TEXT    NOT NULL,
  created_at     TEXT    NOT NULL,           -- UTC ISO 时间
  horizon_days   INTEGER NOT NULL DEFAULT 5, -- 交易日
  price_at_pred  REAL    NOT NULL,           -- 预测时价格
  direction      TEXT    NOT NULL CHECK (direction IN ('bull','bear','neutral')),
  confidence     REAL    NOT NULL CHECK (confidence BETWEEN 0 AND 1),
  thesis_json    TEXT    NOT NULL,           -- 看多/看空理由、买入参考、止损
  model_version  TEXT    NOT NULL,           -- 用的哪个模型
  prompt_version TEXT    NOT NULL,           -- 用的哪版提示词
  input_json     TEXT    NOT NULL,           -- 当时喂给 AI 的全部数据快照
  prev_hash      TEXT    NOT NULL,           -- 上一条记录的哈希
  content_hash   TEXT    NOT NULL UNIQUE     -- 本条哈希，用来证明没被改过
);
CREATE INDEX idx_pred_ticker_time ON predictions (ticker, created_at);

-- 2. 结果表（到期后写入，一条预测最多一条结果）
CREATE TABLE outcomes (
  prediction_id    INTEGER PRIMARY KEY REFERENCES predictions(id),
  evaluated_on     TEXT NOT NULL,    -- 到期日期
  price_at_eval    REAL NOT NULL,
  return_pct       REAL NOT NULL,    -- 个股五日收益
  benchmark_pct    REAL NOT NULL,    -- 同期 VOO 收益
  hit              INTEGER NOT NULL CHECK (hit IN (0,1))
);

-- 3. 模型/提示词版本登记，方便按版本比较成绩
CREATE TABLE model_versions (
  model_version  TEXT, prompt_version TEXT, note TEXT, released_at TEXT,
  PRIMARY KEY (model_version, prompt_version)
);

-- 4. 禁止修改和删除预测
CREATE TRIGGER predictions_no_update BEFORE UPDATE ON predictions
BEGIN SELECT RAISE(ABORT, 'predictions are append-only'); END;
CREATE TRIGGER predictions_no_delete BEFORE DELETE ON predictions
BEGIN SELECT RAISE(ABORT, 'predictions are append-only'); END;
CREATE TRIGGER outcomes_no_update BEFORE UPDATE ON outcomes
BEGIN SELECT RAISE(ABORT, 'outcomes are write-once'); END;

-- 5. 待验收：已到期但还没有结果
CREATE VIEW v_pending AS
SELECT p.* FROM predictions p LEFT JOIN outcomes o ON o.prediction_id = p.id
WHERE o.prediction_id IS NULL;
