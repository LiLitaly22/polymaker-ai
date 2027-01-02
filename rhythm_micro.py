"""Paper-only floor-to-ceiling rhythm engine built from 1-5 second trade bars."""
from __future__ import annotations
from collections import deque
from statistics import median
import math, time


def _num(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


class RhythmMicroEngine:
    """Buy confirmed support retests; sell at the measured repeated ceiling."""
    def __init__(self, state=None, max_loss_pct=50.0, budget_sol=0.01,
                 round_trip_cost_bps=150.0):
        self.state = state or {"position": None, "trades": []}
        self.max_loss_pct = min(50.0, max(1.0, float(max_loss_pct)))
        self.budget_sol = max(0.0001, float(budget_sol))
        self.round_trip_cost_bps = max(0.0, float(round_trip_cost_bps))
        self.bars = deque(maxlen=1800)
        self.current = None
        self.last_side = deque(maxlen=30)

    def add_trade(self, event, received_at=None):
        if not isinstance(event, dict) or event.get("txType") not in ("buy", "sell"):
            return None
        sol, tokens = _num(event.get("solAmount")), _num(event.get("tokenAmount"))
        if sol is None or tokens is None or sol <= 0 or tokens <= 0:
            return None
        price = sol / tokens
        ts = _num(event.get("timestamp")) or received_at or time.time()
        if ts > 10_000_000_000:
            ts /= 1000.0
        bucket, side = int(ts), event["txType"]
        if self.current is None or bucket > self.current["timestamp"]:
            if self.current is not None:
                self.bars.append(self.current)
            self.current = {"timestamp": bucket, "open": price, "high": price,
                "low": price, "close": price, "volume_sol": sol,
                "buys": int(side == "buy"), "sells": int(side == "sell")}
        elif bucket == self.current["timestamp"]:
            self.current["high"] = max(self.current["high"], price)
            self.current["low"] = min(self.current["low"], price)
            self.current["close"] = price
            self.current["volume_sol"] += sol
            self.current["buys"] += int(side == "buy")
            self.current["sells"] += int(side == "sell")
        else:
            return None
        self.last_side.append(side)
        return self.evaluate()

    def _bars_for(self, seconds):
        rows = list(self.bars)
        if len(rows) < seconds * 20:
            return []
        out = []
        # Rolling windows avoid anchoring every grouping to the first bar.
        for end in range(seconds, len(rows) + 1):
            group = rows[end-seconds:end]
            if any(group[j]["timestamp"] != group[0]["timestamp"] + j
                   for j in range(seconds)):
                continue
            out.append({"timestamp": group[0]["timestamp"],
                "open": group[0]["open"], "high": max(x["high"] for x in group),
                "low": min(x["low"] for x in group), "close": group[-1]["close"],
                "volume_sol": sum(x["volume_sol"] for x in group),
                "buys": sum(x["buys"] for x in group),
                "sells": sum(x["sells"] for x in group)})
        return out[-180:]

    @staticmethod
    def _pattern(rows):
        if len(rows) < 20:
            return None
        lows = [x["low"] for x in rows]
        highs = [x["high"] for x in rows]
        swing_lows = [(i, lows[i]) for i in range(1, len(rows)-1)
                      if lows[i] <= lows[i-1] and lows[i] <= lows[i+1]]
        swing_highs = [(i, highs[i]) for i in range(1, len(rows)-1)
                       if highs[i] >= highs[i-1] and highs[i] >= highs[i+1]]
        if len(swing_lows) < 3 or len(swing_highs) < 2:
            return None
        recent_lows = swing_lows[-8:]
        floor = median(v for _, v in recent_lows)
        deviations = [abs(v-floor)/floor for _, v in recent_lows]
        tolerance = max(0.0025, median(deviations)*1.5)
        touches = [(i, v) for i, v in recent_lows
                   if abs(v-floor)/floor <= tolerance]
        if len(touches) < 3:
            return None
        bounces = []
        for idx, value in touches[:-1]:
            end = min(len(rows), idx+9)
            peak = max(x["high"] for x in rows[idx+1:end]) if idx+1 < end else value
            if peak/value-1 >= 0.002:
                bounces.append(peak/value-1)
        if len(bounces) < 2:
            return None
        # Ceiling is the median of recent confirmed swing tops, not a fixed
        # percentage from entry. Require it to be above the current market.
        recent_highs = [v for _, v in swing_highs[-8:]]
        ceiling = median(recent_highs)
        if ceiling <= rows[-1]["close"]:
            return None
        ranges = [(x["high"]-x["low"])/x["close"] for x in rows[-14:]]
        volatility = median(ranges) if ranges else 0.005
        stop_buffer = max(floor*0.003, floor*volatility*1.5)
        return {"floor": floor, "ceiling": ceiling, "tolerance": tolerance,
                "touches": len(touches), "bounce_pct": median(bounces),
                "stop_buffer": stop_buffer}

    def evaluate(self):
        if self.current is None or len(self.bars) < 20:
            return None
        candidates = []
        for seconds in range(1, 6):
            rows = self._bars_for(seconds)
            pattern = self._pattern(rows)
            if pattern:
                candidates.append((seconds, rows, pattern))
        position = self.state.get("position")
        if not candidates:
            return {"action": "HOLD", "reason": "no_confirmed_floor_ceiling_rhythm",
                    "paper_only": True}
        seconds, rows, pattern = max(
            candidates, key=lambda item: (item[2]["touches"], item[2]["bounce_pct"], -item[0]))
        price = rows[-1]["close"]
        if position:
            # Lock the stop immediately at entry; never trail it downward.
            stop, target = position["stop_price"], position["target_price"]
            reason = "buy_in_floor_stop" if price <= stop else (
                "measured_ceiling_take_profit" if price >= target else None)
            if reason:
                gross_pct = (price/position["entry_price"]-1)*100
                cost_pct = self.round_trip_cost_bps/100.0
                trade = {"entry_price": position["entry_price"], "exit_price": price,
                    "entry_time": position["entry_time"], "exit_time": time.time(),
                    "timeframe_seconds": seconds, "support_floor": position["support_floor"],
                    "ceiling": target, "stop_price": stop, "gross_pnl_pct": gross_pct,
                    "estimated_round_trip_cost_pct": cost_pct,
                    "net_pnl_pct": gross_pct-cost_pct, "exit_reason": reason,
                    "paper_only": True}
                self.state.setdefault("trades", []).append(trade)
                self.state["position"] = None
                return {"action": "SELL", "reason": reason, "trade": trade,
                        "paper_only": True, "live_order_submitted": False}
            return {"action": "HOLD", "reason": "floor_to_ceiling_trade_active",
                    "stop_price": stop, "target_price": target,
                    "unrealized_pct": (price/position["entry_price"]-1)*100,
                    "pattern": pattern, "paper_only": True}
        recent = list(self.bars)[-5:]
        buys = sum(x["buys"] for x in recent)
        sells = sum(x["sells"] for x in recent)
        near_floor = price <= pattern["floor"]*(1+pattern["tolerance"]*1.5)
        prior_close = rows[-2]["close"]
        bounce_confirmed = price > prior_close and price > pattern["floor"]*1.001
        if near_floor and bounce_confirmed and buys > sells:
            stop = pattern["floor"] - pattern["stop_buffer"]
            # Enforce the maximum loss cap without moving the stop below its cap.
            stop = max(stop, price*(1-self.max_loss_pct/100))
            if stop >= price or pattern["ceiling"] <= price:
                return {"action": "HOLD", "reason": "invalid_stop_or_ceiling_geometry",
                        "paper_only": True}
            position = {"entry_price": price, "entry_time": time.time(),
                "budget_sol": self.budget_sol, "units": self.budget_sol/price,
                "support_floor": pattern["floor"], "stop_price": stop,
                "target_price": pattern["ceiling"], "timeframe_seconds": seconds}
            self.state["position"] = position
            return {"action": "BUY", "reason": "confirmed_support_retest",
                    "position": dict(position), "pattern": pattern,
                    "paper_only": True, "live_order_submitted": False}
        return {"action": "HOLD", "reason": "waiting_for_floor_retest_and_bounce",
                "pattern": pattern, "near_floor": near_floor,
                "bounce_confirmed": bounce_confirmed, "buy_trade_count": buys,
                "sell_trade_count": sells, "paper_only": True}
