import time
from dataclasses import dataclass, field
from fastapi import FastAPI, Request

app = FastAPI()

DRY_RUN = True
INITIAL_CAPITAL = 160.0
LEVERAGE = 5.0
SIZE_BUF = 0.8

MAX_CONSECUTIVE_LOSSES = 3
MAX_DAILY_LOSS_USDT = 8.0
COOLDOWN_SECONDS = 900 * 2
MAX_SPREAD_PCT = 0.05
MAX_TAIL_ATR_RATIO = 2.2

@dataclass
class BotState:
    has_open_position: bool = False
    last_entry_ts: float = 0.0
    last_side: str = ""
    consecutive_losses: int = 0
    daily_pnl_usdt: float = 0.0
    daily_reset_day: str = ""
    logs: list = field(default_factory=list)

state = BotState()

def reset_daily_if_needed(day_str: str):
    if state.daily_reset_day != day_str:
        state.daily_reset_day = day_str
        state.daily_pnl_usdt = 0.0

def get_market_snapshot(symbol: str) -> dict:
    return {
        "spread_pct": 0.01,
        "tail_atr_ratio": 1.1,
    }

def check_entry_gates(payload: dict, snap: dict) -> tuple[bool, str]:
    now = time.time()
    side = payload.get("side", "")
    entry_ref = float(payload.get("entry_ref", 0.0))
    sl = float(payload.get("sl", 0.0))
    tp1 = float(payload.get("tp1", 0.0))

    if side not in ("LONG", "SHORT"):
        return False, "INVALID_SIDE"
    if entry_ref <= 0 or sl <= 0 or tp1 <= 0:
        return False, "INVALID_PRICE_LEVELS"
    if side == "LONG" and not (sl < entry_ref < tp1):
        return False, "LONG_LEVEL_ORDER_MISMATCH"
    if side == "SHORT" and not (tp1 < entry_ref < sl):
        return False, "SHORT_LEVEL_ORDER_MISMATCH"

    if state.has_open_position:
        return False, "ALREADY_IN_POSITION"
    if side == state.last_side and (now - state.last_entry_ts) < COOLDOWN_SECONDS:
        return False, "COOLDOWN_ACTIVE"

    if state.consecutive_losses >= MAX_CONSECUTIVE_LOSSES:
        return False, "MAX_CONSECUTIVE_LOSSES_REACHED"
    if state.daily_pnl_usdt <= -abs(MAX_DAILY_LOSS_USDT):
        return False, "MAX_DAILY_LOSS_REACHED"

    if snap["spread_pct"] > MAX_SPREAD_PCT:
        return False, f"HIGH_SPREAD_{snap['spread_pct']:.4f}%"
    if snap["tail_atr_ratio"] > MAX_TAIL_ATR_RATIO:
        return False, f"HIGH_VOLATILITY_TAIL_{snap['tail_atr_ratio']:.2f}"

    return True, "APPROVED"

def calculate_qty(equity_usdt: float, price: float) -> float:
    notional = equity_usdt * LEVERAGE * SIZE_BUF
    return round(notional / price, 4)

@app.post("/webhook/tv")
async def receive_tv_webhook(request: Request):
    payload = await request.json()
    day_str = time.strftime("%Y-%m-%d", time.gmtime())
    reset_daily_if_needed(day_str)

    snap = get_market_snapshot(payload.get("symbol", "BTCUSDT.P"))
    ok, reason = check_entry_gates(payload, snap)

    current_equity = INITIAL_CAPITAL + state.daily_pnl_usdt
    price = float(payload.get("entry_ref", 0.0))
    qty = calculate_qty(current_equity, price) if price > 0 else 0.0

    if not ok:
        record = {"status": "BLOCKED", "reason": reason, "payload": payload}
        state.logs.append(record)
        print(record)
        return record

    if DRY_RUN:
        record = {
            "status": "DRY_RUN_APPROVED",
            "side": payload["side"],
            "qty": qty,
            "sl": payload["sl"],
            "tp1": payload["tp1"],
        }
        state.logs.append(record)
        print(record)
        return record

    state.has_open_position = True
    state.last_entry_ts = time.time()
    state.last_side = payload["side"]
    record = {"status": "ORDER_SENT", "side": payload["side"], "qty": qty}
    state.logs.append(record)
    print(record)
    return record

@app.get("/logs")
async def get_logs():
    return {"count": len(state.logs), "logs": state.logs}
