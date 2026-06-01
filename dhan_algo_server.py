#!/usr/bin/env python3
"""
Dhan Algorithmic Options Buying Server — FIXED VERSION
Oracle Free Tier (Ubuntu: 140.245.206.172)

Fixes applied:
  #1/#2 — Real securityId from Dhan option chain (no more "45123")
  #3    — Correct lot sizes: Nifty=65, BankNifty=30, Sensex=20
  #4    — RSI/SMA computed on 5-min candle close data (not tick history)
  #5    — IST market hours gate (9:15–15:30, Mon–Fri only)
  #7b   — Dynamic DTE from today to nearest Thursday
  #9    — Max trades per day enforced
  #10   — Correct Dhan symbol format
  #11   — Telegram alerts on entry/exit

Usage:
  pip install flask dhanhq pandas numpy scipy requests pytz
  python3 dhan_algo_server.py
"""

import os, sys, time, json, logging, threading, math
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
import pandas as pd
import numpy as np
from flask import Flask, jsonify, request

try:
    from dhanhq import dhanhq
except ImportError:
    dhanhq = None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler("dhan_bot.log"), logging.StreamHandler(sys.stdout)]
)

app = Flask(__name__)
IST = ZoneInfo("Asia/Kolkata")

# ── Lot sizes (FIX #3) ────────────────────────────────────────────────────────
LOT_SIZES = {
    "NIFTY":     65,
    "BANKNIFTY": 30,
    "SENSEX":    20,
}

# ── Global bot state ──────────────────────────────────────────────────────────
bot_state = {
    "is_active":         False,
    "server_status":     "ONLINE",
    "dhan_client_id":    "",
    "dhan_token":        "",
    "trading_index":     "NIFTY",
    "lot_size":          65,           # FIX #3
    "stop_loss_pct":     25.0,
    "target_pct":        50.0,
    "trailing_pct":      15.0,
    "iv_threshold":      20.0,
    "delta_min":         0.45,
    "delta_max":         0.55,
    "max_trades_per_day": 3,           # FIX #9
    "telegram_bot_token": "",
    "telegram_chat_id":   "",

    # Live data
    "spot_price":        23611.90,
    "rsi_9":             50.0,
    "sma_5":             23605.0,
    "sma_15":            23600.0,
    "live_iv":           15.0,         # FIX #6: from option chain
    "total_pnl":         0.0,
    "today_trade_count": 0,            # FIX #9
    "active_trades":     [],
    "completed_trades":  [],
    "logs":              []
}

def add_log(message, level="INFO"):
    logging.info(message)
    bot_state["logs"].append({
        "timestamp": int(time.time() * 1000),
        "message":   message,
        "level":     level
    })
    if len(bot_state["logs"]) > 300:
        bot_state["logs"].pop(0)

# ── Market hours (FIX #5) ─────────────────────────────────────────────────────
def is_market_open() -> bool:
    now = datetime.now(IST)
    if now.weekday() >= 5:          # Saturday=5, Sunday=6
        return False
    t = now.time()
    return time_ge(t, 9, 15) and time_le(t, 15, 30)

def is_entry_window() -> bool:
    now = datetime.now(IST)
    if now.weekday() >= 5:
        return False
    t = now.time()
    return time_ge(t, 9, 20) and time_le(t, 15, 15)

def time_ge(t, h, m): return (t.hour, t.minute) >= (h, m)
def time_le(t, h, m): return (t.hour, t.minute) <= (h, m)

def days_to_expiry() -> float:
    """FIX #7b: dynamic DTE to nearest weekly Thursday"""
    today = date.today()
    days_ahead = (3 - today.weekday()) % 7   # 3 = Thursday
    if days_ahead == 0:
        days_ahead = 7
    expiry = today + timedelta(days=days_ahead)
    dte = (expiry - today).days
    return max(0.5, float(dte))

def current_expiry_str() -> str:
    """FIX #10: Dhan expiry format DDMONYYYY"""
    today = date.today()
    days_ahead = (3 - today.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7
    expiry = today + timedelta(days=days_ahead)
    return expiry.strftime("%d%b%Y").upper()   # e.g. "05JUN2025"

def build_symbol(index: str, strike: int, opt_type: str) -> str:
    """FIX #10: correct Dhan symbol format"""
    return f"{index.upper()}{current_expiry_str()}{strike}{opt_type}"

# ── Black-Scholes Greeks ──────────────────────────────────────────────────────
def norm_cdf(x):
    try:
        from scipy.stats import norm
        return norm.cdf(x)
    except ImportError:
        a1, a2, a3, a4, a5, p = 0.319381530, -0.356563782, 1.781477937, -1.821255978, 1.330274429, 0.2316419
        sign = 1 if x >= 0 else -1
        x = abs(x)
        t = 1.0 / (1.0 + p * x)
        y = 1.0 - 1/math.sqrt(2*math.pi)*math.exp(-x*x/2)*(a1*t+a2*t**2+a3*t**3+a4*t**4+a5*t**5)
        return y if sign == 1 else 1.0 - y

def calculate_greeks(spot, strike, dte, iv, r=0.07):
    T = max(dte / 365.0, 0.0001)
    s = max(iv / 100.0, 0.01)
    d1 = (math.log(spot/strike) + (r + s*s/2)*T) / (s*math.sqrt(T))
    d2 = d1 - s*math.sqrt(T)
    call_delta = norm_cdf(d1)
    call_price = spot*call_delta - strike*math.exp(-r*T)*norm_cdf(d2)
    put_price  = strike*math.exp(-r*T)*norm_cdf(-d2) - spot*norm_cdf(-d1)
    return {
        "call_price": max(call_price, 1.0),
        "put_price":  max(put_price, 1.0),
        "call_delta": call_delta,
        "put_delta":  call_delta - 1.0
    }

# ── Dhan API helpers ──────────────────────────────────────────────────────────
def dhan_headers():
    return {
        "access-token":  bot_state["dhan_token"],
        "Accept":        "application/json",
        "Content-Type":  "application/json"
    }

def fetch_spot_price() -> float:
    import requests
    spot = bot_state["spot_price"]
    cid  = bot_state["dhan_client_id"]
    tok  = bot_state["dhan_token"]
    sec  = "25" if "BANK" in bot_state["trading_index"].upper() else "13"

    if cid and tok:
        try:
            payload = {"instruments": [{"exchangeSegment": "NSE_INDEX", "securityId": sec}]}
            r = requests.post("https://api.dhan.co/v2/marketfeed/ltp",
                              headers=dhan_headers(), json=payload, timeout=5)
            if r.status_code == 200:
                data = r.json().get("data", {})
                for k, v in data.items():
                    p = float(v.get("lastTradedPrice", 0))
                    if p > 0:
                        return p
        except Exception as e:
            add_log(f"Dhan spot fetch error: {e}", "WARNING")

    # Yahoo fallback
    try:
        sym = "^NSEBANK" if "BANK" in bot_state["trading_index"].upper() else "^NSEI"
        r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}",
                         headers={"User-Agent": "Mozilla/5.0"}, timeout=5)
        if r.status_code == 200:
            p = r.json()["chart"]["result"][0]["meta"].get("regularMarketPrice", 0)
            if p > 0:
                return float(p)
    except Exception as e:
        add_log(f"Yahoo fallback error: {e}", "WARNING")

    return spot

def fetch_option_chain_security_ids(atm_strike: float) -> dict:
    """FIX #1/#2: get real securityIds from Dhan option chain"""
    import requests
    if not bot_state["dhan_token"]:
        return {}
    sec = "25" if "BANK" in bot_state["trading_index"].upper() else "13"
    payload = {
        "UnderlyingScrip": sec,
        "UnderlyingSeg":   "NSE_INDEX",
        "Expiry":          current_expiry_str()
    }
    try:
        r = requests.post("https://api.dhan.co/v2/optionchain",
                          headers=dhan_headers(), json=payload, timeout=8)
        if r.status_code != 200:
            add_log(f"Option chain HTTP {r.status_code}", "WARNING")
            return {}
        oc = r.json().get("data", {}).get("oc", [])
        result = {}
        for row in oc:
            s = row.get("strikePrice", 0)
            call = row.get("call", {})
            put  = row.get("put", {})
            result[s] = {
                "call_sec_id": call.get("securityId", ""),
                "put_sec_id":  put.get("securityId", ""),
                "call_ltp":    call.get("lastTradedPrice", 0),
                "put_ltp":     put.get("lastTradedPrice", 0),
                "call_iv":     call.get("impliedVolatility", 0),
                "put_iv":      put.get("impliedVolatility", 0),
                "call_delta":  call.get("delta", 0),
                "put_delta":   put.get("delta", 0),
            }
        return result
    except Exception as e:
        add_log(f"Option chain fetch error: {e}", "WARNING")
        return {}

def fetch_5min_candles() -> list:
    """FIX #4: 5-min candle OHLCV for RSI/SMA"""
    import requests
    if not bot_state["dhan_token"]:
        return []
    sec = "25" if "BANK" in bot_state["trading_index"].upper() else "13"
    payload = {
        "securityId":      sec,
        "exchangeSegment": "NSE_INDEX",
        "instrument":      "INDEX",
        "interval":        "5",
        "oi":              False
    }
    try:
        r = requests.post("https://api.dhan.co/v2/charts/intraday",
                          headers=dhan_headers(), json=payload, timeout=8)
        if r.status_code != 200:
            return []
        d = r.json()
        ts = d.get("timestamp", [])
        closes = d.get("close", [])
        return [{"ts": ts[i], "close": closes[i]} for i in range(len(closes))]
    except Exception as e:
        add_log(f"5-min candles error: {e}", "WARNING")
        return []

def calculate_rsi(closes: list, period: int = 9) -> float:
    """FIX #4: RSI on candle closes"""
    if len(closes) < period + 1:
        return 50.0
    slice_ = closes[-(period + 1):]
    gains = losses = 0.0
    for i in range(1, len(slice_)):
        diff = slice_[i] - slice_[i-1]
        if diff > 0: gains += diff
        else:        losses -= diff
    if losses == 0: return 100.0
    rs = (gains / period) / (losses / period)
    return 100.0 - (100.0 / (1.0 + rs))

def place_order(security_id: str, symbol: str, qty: int, tx_type: str) -> str | None:
    """FIX #1: use real security_id; FIX #3: correct qty"""
    import requests
    if not security_id:
        add_log(f"ABORT: empty securityId for {symbol}", "ERROR")
        return None
    payload = {
        "dhanClientId":    bot_state["dhan_client_id"],
        "correlationId":   f"bot_{int(time.time())}",
        "transactionType": tx_type,
        "exchangeSegment": "NSE_FNO",
        "productType":     "INTRADAY",
        "orderType":       "MARKET",
        "validity":        "DAY",
        "securityId":      security_id,
        "quantity":        qty,
        "price":           0.0
    }
    try:
        r = requests.post("https://api.dhan.co/v2/orders",
                          headers=dhan_headers(), json=payload, timeout=8)
        body = r.json()
        add_log(f"Order result [{symbol} {tx_type}]: {body}", "INFO")
        if r.status_code in (200, 201):
            return body.get("orderId", f"DHAN_{int(time.time())}")
    except Exception as e:
        add_log(f"Order exception: {e}", "ERROR")
    return None

def send_telegram(message: str):
    """FIX #11: Telegram alerts"""
    tok = bot_state.get("telegram_bot_token", "")
    cid = bot_state.get("telegram_chat_id", "")
    if not tok or not cid:
        return
    try:
        import requests
        requests.post(
            f"https://api.telegram.org/bot{tok}/sendMessage",
            json={"chat_id": cid, "text": message},
            timeout=5
        )
    except Exception as e:
        add_log(f"Telegram error: {e}", "WARNING")

# ── Worker thread ─────────────────────────────────────────────────────────────

class DhanAlgoWorker(threading.Thread):
    def __init__(self):
        super().__init__()
        self.daemon = True
        self.running = False
        self.candle_closes: list = []
        self.option_chain: dict = {}
        self.chain_fetch_ts = 0
        self.candle_fetch_ts = 0

    def run(self):
        self.running = True
        add_log("Algo worker thread started.", "INFO")
        # Reset today's trade count at midnight
        last_date = date.today()

        while self.running:
            try:
                # Reset daily counter at midnight
                today = date.today()
                if today != last_date:
                    bot_state["today_trade_count"] = 0
                    last_date = today

                self.process_tick()
            except Exception as e:
                add_log(f"Tick error: {e}", "ERROR")
            time.sleep(2)

    def process_tick(self):
        now = time.time()

        # FIX #5: skip entirely if market closed
        if not is_market_open():
            return

        # Fetch live spot
        spot = fetch_spot_price()
        bot_state["spot_price"] = spot

        # Refresh 5-min candles every 5 min (FIX #4)
        if now - self.candle_fetch_ts > 300:
            candles = fetch_5min_candles()
            if candles:
                self.candle_closes = [c["close"] for c in candles]
            self.candle_fetch_ts = now

        # Refresh option chain every 30 sec (FIX #1/#6)
        if now - self.chain_fetch_ts > 30:
            self.option_chain = fetch_option_chain_security_ids(spot)
            if self.option_chain:
                # Extract ATM IV (FIX #6)
                interval = 100 if spot > 35000 else 50
                atm = round(spot / interval) * interval
                row = self.option_chain.get(float(atm), {})
                iv = row.get("call_iv", 0) or row.get("put_iv", 0)
                if iv > 0:
                    bot_state["live_iv"] = iv
            self.chain_fetch_ts = now

        # FIX #4: indicators from candle closes
        closes = self.candle_closes
        if len(closes) >= 15:
            bot_state["sma_5"]  = float(np.mean(closes[-5:]))
            bot_state["sma_15"] = float(np.mean(closes[-15:]))
            bot_state["rsi_9"]  = calculate_rsi(closes, 9)

        if not bot_state["is_active"]:
            return

        # FIX #9: max trades per day
        if bot_state["today_trade_count"] >= bot_state["max_trades_per_day"]:
            return

        if bot_state["active_trades"]:
            self.evaluate_active_trades()
            return

        # FIX #5: only enter during entry window
        if not is_entry_window():
            return

        self.evaluate_entry_conditions()
        self.evaluate_active_trades()

    def evaluate_entry_conditions(self):
        rsi   = bot_state["rsi_9"]
        sma5  = bot_state["sma_5"]
        sma15 = bot_state["sma_15"]
        spot  = bot_state["spot_price"]
        iv    = bot_state["live_iv"]       # FIX #6: real IV

        # FIX #6: IV filter on real data
        if iv > bot_state["iv_threshold"]:
            return

        bullish = sma5 > sma15 and rsi > 53
        bearish = sma5 < sma15 and rsi < 47

        if not bullish and not bearish:
            return

        interval = 100 if spot > 35000 else 50
        atm = round(spot / interval) * interval
        chain_row = self.option_chain.get(float(atm), {})

        dte  = days_to_expiry()   # FIX #7b
        # FIX #3: correct lot size
        lot  = LOT_SIZES.get(bot_state["trading_index"].upper(), 65)
        bot_state["lot_size"] = lot

        if bullish:
            sec_id  = chain_row.get("call_sec_id", "")
            premium = chain_row.get("call_ltp", 0)
            if premium <= 0:
                greeks  = calculate_greeks(spot, atm, dte, iv)
                premium = greeks["call_price"]
            symbol = build_symbol(bot_state["trading_index"], atm, "CE")  # FIX #10
            self.execute_order(symbol, "CE", atm, premium, lot, sec_id)

        elif bearish:
            sec_id  = chain_row.get("put_sec_id", "")
            premium = chain_row.get("put_ltp", 0)
            if premium <= 0:
                greeks  = calculate_greeks(spot, atm, dte, iv)
                premium = greeks["put_price"]
            symbol = build_symbol(bot_state["trading_index"], atm, "PE")  # FIX #10
            self.execute_order(symbol, "PE", atm, premium, lot, sec_id)

    def execute_order(self, symbol, opt_type, strike, price, qty, sec_id):
        sl     = price * (1.0 - bot_state["stop_loss_pct"] / 100.0)
        target = price * (1.0 + bot_state["target_pct"]  / 100.0)

        order_id = f"PAPER_{int(time.time())}"
        if bot_state["dhan_client_id"] and bot_state["dhan_token"]:
            live_id = place_order(sec_id, symbol, qty, "BUY")
            if live_id:
                order_id = live_id
                add_log(f"✅ ORDER PLACED: {symbol} qty={qty} @ ₹{price:.2f} | ID: {order_id}", "SUCCESS")
                send_telegram(f"🟢 ENTRY: {symbol}\nQty: {qty} @ ₹{price:.2f}\nSL: ₹{sl:.2f} | T: ₹{target:.2f}\nOrder: {order_id}")
            else:
                add_log(f"❌ Dhan rejected order for {symbol} — entry aborted", "ERROR")
                return
        else:
            add_log(f"📋 [PAPER] {symbol} qty={qty} @ ₹{price:.2f}", "INFO")

        order = {
            "id":               int(time.time()),
            "symbol":           symbol,
            "security_id":      sec_id,           # FIX #1: store real id
            "strike":           strike,
            "optionType":       opt_type,
            "entryPrice":       price,
            "currentPrice":     price,
            "stopLoss":         sl,
            "targetPrice":      target,
            "trailingStopLoss": sl,
            "highestPrice":     price,
            "quantity":         qty,
            "pnl":              0.0,
            "status":           "ACTIVE",
            "entryTime":        int(time.time() * 1000)
        }
        bot_state["active_trades"].append(order)
        bot_state["today_trade_count"] += 1    # FIX #9
        add_log(f"🎯 Position opened. SL ₹{sl:.2f} | T ₹{target:.2f}", "INFO")

    def evaluate_active_trades(self):
        spot  = bot_state["spot_price"]
        chain = self.option_chain

        for trade in list(bot_state["active_trades"]):
            # Try live chain price first
            interval = 100 if spot > 35000 else 50
            strike   = trade["strike"]
            row      = chain.get(float(strike), {})
            key      = "call_ltp" if trade["optionType"] == "CE" else "put_ltp"
            fresh    = float(row.get(key, 0))

            if fresh <= 0:
                # B-S fallback with dynamic DTE (FIX #7b)
                dte    = days_to_expiry()
                greeks = calculate_greeks(spot, strike, dte, bot_state["live_iv"])
                fresh  = greeks["call_price"] if trade["optionType"] == "CE" else greeks["put_price"]

            fresh = max(fresh, 1.0)
            pnl   = (fresh - trade["entryPrice"]) * trade["quantity"]
            trade["currentPrice"] = fresh
            trade["pnl"]          = pnl

            # Trailing SL step-up
            if fresh > trade["highestPrice"]:
                trade["highestPrice"] = fresh
                new_tsl = fresh * (1.0 - bot_state["trailing_pct"] / 100.0)
                if new_tsl > trade["trailingStopLoss"]:
                    trade["trailingStopLoss"] = new_tsl
                    add_log(f"⬆️ TSL stepped: ₹{new_tsl:.2f} for {trade['symbol']}", "WARNING")

            exit_trade = False; status = ""; reason = ""

            if fresh <= trade["stopLoss"]:
                exit_trade = True; status = "SL_HIT"
                reason = f"Hard SL hit at ₹{fresh:.2f}"
            elif fresh <= trade["trailingStopLoss"] and fresh > trade["entryPrice"]:
                exit_trade = True; status = "TRAILING_SL_HIT"
                reason = f"Trailing SL at ₹{fresh:.2f}"
            elif fresh >= trade["targetPrice"]:
                exit_trade = True; status = "TARGET_HIT"
                reason = f"Target hit at ₹{fresh:.2f}"

            if exit_trade:
                if bot_state["dhan_client_id"] and trade["security_id"]:
                    sell_id = place_order(trade["security_id"], trade["symbol"],
                                         trade["quantity"], "SELL")
                    if not sell_id:
                        add_log(f"❌ SELL rejected for {trade['symbol']} — check Dhan immediately!", "ERROR")

                sign = "+" if pnl >= 0 else ""
                msg  = f"🏁 {trade['symbol']} closed. {reason}. PnL: ₹{sign}{pnl:.2f}"
                add_log(msg, "SUCCESS" if pnl >= 0 else "ERROR")
                send_telegram(msg)   # FIX #11

                trade["status"]   = status
                trade["exitTime"] = int(time.time() * 1000)
                bot_state["active_trades"].remove(trade)
                bot_state["completed_trades"].append(trade)
                bot_state["total_pnl"] += pnl

worker = DhanAlgoWorker()

# ── REST API ──────────────────────────────────────────────────────────────────

@app.route("/status", methods=["GET"])
def get_status():
    return jsonify({
        "status":                   bot_state["server_status"],
        "bot_running":              bot_state["is_active"],
        "spot":                     bot_state["spot_price"],
        "rsi":                      bot_state["rsi_9"],
        "sma5":                     bot_state["sma_5"],
        "sma15":                    bot_state["sma_15"],
        "live_iv":                  bot_state["live_iv"],
        "total_pnl":                bot_state["total_pnl"],
        "today_trade_count":        bot_state["today_trade_count"],
        "active_positions_count":   len(bot_state["active_trades"]),
        "market_open":              is_market_open()
    })

@app.route("/logs",      methods=["GET"])
def get_logs():       return jsonify(bot_state["logs"])

@app.route("/positions", methods=["GET"])
def get_positions():
    return jsonify({
        "active":    bot_state["active_trades"],
        "completed": bot_state["completed_trades"]
    })

@app.route("/configure", methods=["POST"])
def configure_bot():
    data = request.json or {}
    fields = [
        "dhan_client_id", "dhan_token", "trading_index", "lot_size",
        "stop_loss_pct", "target_pct", "trailing_pct", "iv_threshold",
        "max_trades_per_day", "telegram_bot_token", "telegram_chat_id"
    ]
    for f in fields:
        if f in data:
            bot_state[f] = data[f]
    # Enforce correct lot size if not overridden
    if "lot_size" not in data:
        bot_state["lot_size"] = LOT_SIZES.get(bot_state["trading_index"].upper(), 65)
    add_log("Settings updated from Android app.", "INFO")
    return jsonify({"status": "SUCCESS"})

@app.route("/start", methods=["POST"])
def start_bot():
    if not bot_state["is_active"]:
        bot_state["is_active"] = True
        add_log("Bot STARTED.", "SUCCESS")
    return jsonify({"status": "SUCCESS", "bot_running": True})

@app.route("/stop", methods=["POST"])
def stop_bot():
    if bot_state["is_active"]:
        bot_state["is_active"] = False
        add_log("Bot STOPPED.", "WARNING")
    return jsonify({"status": "SUCCESS", "bot_running": False})

if __name__ == "__main__":
    worker.start()
    app.run(host="0.0.0.0", port=5000)
