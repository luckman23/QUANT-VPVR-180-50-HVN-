import os
import time
from datetime import datetime, timezone
from typing import Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

app = FastAPI(title="QUANT-VPVR-180-50-HVN Webhook Server")


def env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


# --- 환경변수 기반 설정값 ---
DRY_RUN: bool = env_bool("DRY_RUN", True)
WEBHOOK_SECRET: Optional[str] = os.getenv("WEBHOOK_SECRET")  # 설정 시 secret 일치 검증

EQUITY_USDT: float = env_float("EQUITY_USDT", 160.0)
RISK_PER_TRADE_PCT: float = env_float("RISK_PER_TRADE_PCT", 1.0)  # 계좌 대비 1회 리스크(%)
MAX_LEVERAGE: float = env_float("MAX_LEVERAGE", 5.0)
MIN_QTY: float = env_float("MIN_QTY", 0.001)

COOLDOWN_SECONDS: int = env_int("COOLDOWN_SECONDS", 900)  # 15분봉 기준 900초
MAX_CONSECUTIVE_LOSSES: int = env_int("MAX_CONSECUTIVE_LOSSES", 3)
MAX_DAILY_LOSS_USDT: float = env_float("MAX_DAILY_LOSS_USDT", 15.0)  # 일일 허용 손실 한도(양수 입력)
MAX_SPREAD_PCT: float = env_float("MAX_SPREAD_PCT", 0.10)
MAX_VOLATILITY_PCT: float = env_float("MAX_VOLATILITY_PCT", 4.5)
MAX_LOGS: int = env_int("MAX_LOGS", 200)


class WebhookSignal(BaseModel):
    strategy: str = "v4.6.4_180_50"
    symbol: str = "BTCUSDT.P"
    timeframe: str = "15"
    side: str  # "LONG" or "SHORT"
    entry_ref: float = Field(..., gt=0)
    sl: float = Field(..., gt=0)
    tp1: Optional[float] = Field(default=None, gt=0)
    bar_time: Optional[int] = None
    spread_pct: float = Field(default=0.0, ge=0)
    volatility_pct: float = Field(default=0.0, ge=0)
    secret: Optional[str] = None


class ClosePositionPayload(BaseModel):
    symbol: str = "BTCUSDT.P"
    pnl_usdt: float
    reason: str = "CLOSED"  # TP1, SL, TIME_STOP, REVERSE, MANUAL
    secret: Optional[str] = None


class BotState:
    def __init__(self) -> None:
        self.trading_day: str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.has_open_position: bool = False
        self.open_side: Optional[str] = None
        self.open_entry_ref: Optional[float] = None
        self.open_qty: float = 0.0
        self.last_signal_ts: float = 0.0
        self.last_bar_time: Optional[int] = None
        self.consecutive_losses: int = 0
        self.daily_pnl_usdt: float = 0.0
        self.logs: list[dict] = []

    def roll_day_if_needed(self) -> None:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if today != self.trading_day:
            self.trading_day = today
            self.daily_pnl_usdt = 0.0
            self.consecutive_losses = 0

    def append_log(self, item: dict) -> None:
        self.logs.append(item)
        if len(self.logs) > MAX_LOGS:
            self.logs = self.logs[-MAX_LOGS:]


state = BotState()


def verify_secret(provided: Optional[str]) -> None:
    if WEBHOOK_SECRET and provided != WEBHOOK_SECRET:
        raise HTTPException(status_code=401, detail="Invalid webhook secret")


def calculate_order_qty(entry_ref: float, sl: float) -> tuple[float, Optional[str]]:
    stop_dist = abs(entry_ref - sl)
    if stop_dist <= 0:
        return 0.0, "INVALID_STOP_DISTANCE"

    risk_budget_usdt = EQUITY_USDT * (RISK_PER_TRADE_PCT / 100.0)
    qty_by_risk = risk_budget_usdt / stop_dist
    max_notional_usdt = EQUITY_USDT * MAX_LEVERAGE
    qty_by_leverage = max_notional_usdt / entry_ref

    qty = round(min(qty_by_risk, qty_by_leverage), 4)
    if qty < MIN_QTY:
        return 0.0, "QTY_BELOW_MIN"
    return qty, None


@app.get("/health")
def health() -> dict:
    state.roll_day_if_needed()
    return {
        "ok": True,
        "dry_run": DRY_RUN,
        "trading_day": state.trading_day,
        "has_open_position": state.has_open_position,
        "daily_pnl_usdt": round(state.daily_pnl_usdt, 4),
        "consecutive_losses": state.consecutive_losses,
    }


@app.get("/logs")
def get_logs() -> dict:
    return {
        "count": len(state.logs),
        "state": {
            "trading_day": state.trading_day,
            "has_open_position": state.has_open_position,
            "open_side": state.open_side,
            "daily_pnl_usdt": round(state.daily_pnl_usdt, 4),
            "consecutive_losses": state.consecutive_losses,
            "dry_run": DRY_RUN,
        },
        "logs": state.logs,
    }


@app.post("/webhook/tv")
def receive_tv_webhook(payload: WebhookSignal) -> dict:
    verify_secret(payload.secret)
    state.roll_day_if_needed()

    side = payload.side.upper().strip()
    now_ts = time.time()
    block_reason: Optional[str] = None

    if side not in {"LONG", "SHORT"}:
        block_reason = "INVALID_SIDE"
    elif state.has_open_position:
        block_reason = "POSITION_ALREADY_OPEN"
    elif state.last_bar_time is not None and payload.bar_time == state.last_bar_time:
        block_reason = "DUPLICATE_BAR"
    elif now_ts - state.last_signal_ts < COOLDOWN_SECONDS:
        block_reason = "COOLDOWN_ACTIVE"
    elif state.consecutive_losses >= MAX_CONSECUTIVE_LOSSES:
        block_reason = "MAX_CONSECUTIVE_LOSSES_REACHED"
    elif state.daily_pnl_usdt <= -abs(MAX_DAILY_LOSS_USDT):
        block_reason = "MAX_DAILY_LOSS_REACHED"
    elif payload.spread_pct > MAX_SPREAD_PCT:
        block_reason = "SPREAD_TOO_HIGH"
    elif payload.volatility_pct > MAX_VOLATILITY_PCT:
        block_reason = "VOLATILITY_TOO_HIGH"

    if block_reason:
        log_entry = {
            "status": "BLOCKED",
            "reason": block_reason,
            "symbol": payload.symbol,
            "side": side,
            "entry_ref": payload.entry_ref,
            "daily_pnl_usdt": round(state.daily_pnl_usdt, 4),
            "consecutive_losses": state.consecutive_losses,
            "ts": int(now_ts),
        }
        state.append_log(log_entry)
        return {"ok": False, "log": log_entry}

    qty, qty_err = calculate_order_qty(payload.entry_ref, payload.sl)
    if qty_err:
        log_entry = {
            "status": "BLOCKED",
            "reason": qty_err,
            "symbol": payload.symbol,
            "side": side,
            "entry_ref": payload.entry_ref,
            "sl": payload.sl,
            "ts": int(now_ts),
        }
        state.append_log(log_entry)
        return {"ok": False, "log": log_entry}

    state.last_signal_ts = now_ts
    state.last_bar_time = payload.bar_time

    if DRY_RUN:
        # DRY_RUN 모드에서도 포지션 중복 진입 테스트를 원하면 아래 두 줄을 켜고,
        # 연속 테스트 편의를 위해 False로 두고 싶다면 주석 처리하세요.
        # state.has_open_position = True
        # state.open_side = side
        # state.open_entry_ref = payload.entry_ref
        # state.open_qty = qty
        status_label = "DRY_RUN_APPROVED"
    else:
        # 실제 거래소 주문 실행 자리 (검증 후 연동)
        state.has_open_position = True
        state.open_side = side
        state.open_entry_ref = payload.entry_ref
        state.open_qty = qty
        status_label = "LIVE_ORDER_APPROVED"

    log_entry = {
        "status": status_label,
        "symbol": payload.symbol,
        "side": side,
        "qty": qty,
        "entry_ref": payload.entry_ref,
        "sl": payload.sl,
        "tp1": payload.tp1,
        "daily_pnl_usdt": round(state.daily_pnl_usdt, 4),
        "consecutive_losses": state.consecutive_losses,
        "ts": int(now_ts),
    }
    state.append_log(log_entry)
    return {"ok": True, "log": log_entry}


@app.post("/position/close")
def close_position(payload: ClosePositionPayload) -> dict:
    verify_secret(payload.secret)
    state.roll_day_if_needed()

    state.has_open_position = False
    state.open_side = None
    state.open_entry_ref = None
    state.open_qty = 0.0

    state.daily_pnl_usdt += payload.pnl_usdt
    if payload.pnl_usdt < 0:
        state.consecutive_losses += 1
    else:
        state.consecutive_losses = 0

    log_entry = {
        "status": "POSITION_CLOSED",
        "symbol": payload.symbol,
        "pnl_usdt": round(payload.pnl_usdt, 4),
        "reason": payload.reason,
        "daily_pnl_usdt": round(state.daily_pnl_usdt, 4),
        "consecutive_losses": state.consecutive_losses,
        "has_open_position": state.has_open_position,
        "ts": int(time.time()),
    }
    state.append_log(log_entry)
    return {"ok": True, "log": log_entry}
