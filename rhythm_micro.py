"""Paper-only 1-5 second support/bounce rhythm engine."""
from __future__ import annotations
from collections import deque
from statistics import median
import math, time

def _num(v):
    try:
        x=float(v)
        return x if math.isfinite(x) else None
    except (TypeError,ValueError):
        return None

class RhythmMicroEngine:
    """Build 1s bars from PumpPortal trades and test 1-5s support rhythms."""
    def __init__(self,state=None,max_loss_pct=50.0,budget_sol=0.01):
        self.state=state or {"position":None,"trades":[]}
        self.max_loss_pct=min(50.0,max(1.0,float(max_loss_pct)))
        self.budget_sol=max(0.0001,float(budget_sol))
        self.bars=deque(maxlen=900); self.current=None; self.last_side=deque(maxlen=30)

    def add_trade(self,event,received_at=None):
        if not isinstance(event,dict) or event.get("txType") not in ("buy","sell"): return None
        sol=_num(event.get("solAmount")); tokens=_num(event.get("tokenAmount"))
        if sol is None or tokens is None or sol<=0 or tokens<=0: return None
        price=sol/tokens
        if not math.isfinite(price) or price<=0: return None
        ts=_num(event.get("timestamp")) or received_at or time.time()
        if ts>10_000_000_000: ts/=1000.0
        bucket=int(ts); side=event["txType"]
        if self.current is None or bucket>self.current["timestamp"]:
            if self.current is not None: self.bars.append(self.current)
            self.current={"timestamp":bucket,"open":price,"high":price,"low":price,
                "close":price,"volume_sol":sol,"buys":int(side=="buy"),"sells":int(side=="sell")}
        elif bucket==self.current["timestamp"]:
            self.current["high"]=max(self.current["high"],price)
            self.current["low"]=min(self.current["low"],price); self.current["close"]=price
            self.current["volume_sol"]+=sol; self.current["buys"]+=int(side=="buy")
            self.current["sells"]+=int(side=="sell")
        else: return None
        self.last_side.append(side)
        return self.evaluate()

    def _bars_for(self,seconds):
        rows=list(self.bars)
        if len(rows)<seconds*20: return []
        out=[]
        for i in range(0,len(rows)-seconds+1,seconds):
            group=rows[i:i+seconds]
            if len(group)!=seconds or any(group[j]["timestamp"]!=group[0]["timestamp"]+j for j in range(seconds)): continue
            out.append({"timestamp":group[0]["timestamp"],"open":group[0]["open"],
                "high":max(x["high"] for x in group),"low":min(x["low"] for x in group),
                "close":group[-1]["close"],"volume_sol":sum(x["volume_sol"] for x in group),
                "buys":sum(x["buys"] for x in group),"sells":sum(x["sells"] for x in group)})
        return out[-120:]

    @staticmethod
    def _pattern(rows):
        if len(rows)<20: return None
        lows=[x["low"] for x in rows]
        swings=[(i,lows[i]) for i in range(1,len(rows)-1)
                if lows[i]<=lows[i-1] and lows[i]<=lows[i+1]]
        if len(swings)<3: return None
        recent=swings[-8:]; floor=median(v for _,v in recent)
        deviations=[abs(v-floor)/floor for _,v in recent]
        tolerance=max(0.0025,median(deviations)*1.5)
        touches=[(i,v) for i,v in recent if abs(v-floor)/floor<=tolerance]
        if len(touches)<3: return None
        bounce=[]
        for idx,value in touches[:-1]:
            end=min(len(rows),idx+8)
            peak=max(x["high"] for x in rows[idx+1:end]) if idx+1<end else value
            if peak/value-1>0.002: bounce.append(peak/value-1)
        if len(bounce)<2: return None
        ranges=[(x["high"]-x["low"])/x["close"] for x in rows[-14:]]
        atr=median(ranges) if ranges else 0.005
        buffer=max(floor*0.003,floor*atr*1.5)
        return {"floor":floor,"tolerance":tolerance,"touches":len(touches),
                "bounce_pct":median(bounce),"stop_buffer":buffer}

    def evaluate(self):
        if self.current is None or len(self.bars)<20: return None
        outcomes=[]
        for seconds in range(1,6):
            rows=self._bars_for(seconds); pattern=self._pattern(rows)
            if pattern: outcomes.append((seconds,rows,pattern))
        position=self.state.get("position")
        if not outcomes:
            if position and self.current["close"]<=position.get("adaptive_stop",position["entry_price"]*(1-self.max_loss_pct/100)):
                price=self.current["close"]; entry=position["entry_price"]
                trade={"entry_price":entry,"exit_price":price,"pnl_pct":(price/entry-1)*100,
                    "exit_time":time.time(),"exit_reason":"support_pattern_lost_at_adaptive_stop","paper_only":True}
                self.state.setdefault("trades",[]).append(trade); self.state["position"]=None
                return {"action":"SELL","reason":trade["exit_reason"],"trade":trade,"paper_only":True}
            return {"action":"HOLD","reason":"no_repeated_support_pattern","paper_only":True}
        seconds,rows,p=max(outcomes,key=lambda x:(x[2]["touches"],x[2]["bounce_pct"],-x[0]))
        price=rows[-1]["close"]
        if position:
            entry=position["entry_price"]
            stop=max(p["floor"]-p["stop_buffer"],entry*(1-self.max_loss_pct/100))
            target=entry*(1+p["bounce_pct"])
            reason="adaptive_support_stop" if price<=stop else "rhythm_bounce_target" if price>=target else None
            if reason:
                trade={"entry_price":entry,"exit_price":price,"pnl_pct":(price/entry-1)*100,
                    "entry_time":position["entry_time"],"exit_time":time.time(),
                    "timeframe_seconds":seconds,"support_floor":p["floor"],
                    "adaptive_stop":stop,"target":target,"exit_reason":reason,"paper_only":True}
                self.state.setdefault("trades",[]).append(trade); self.state["position"]=None
                return {"action":"SELL","reason":reason,"trade":trade,"paper_only":True}
            position.update({"adaptive_stop":stop,"target":target,"support_floor":p["floor"],
                             "timeframe_seconds":seconds})
            return {"action":"HOLD","reason":"rhythm_still_valid","unrealized_pct":(price/entry-1)*100,
                    "adaptive_stop":stop,"target":target,"pattern":p,"paper_only":True}
        recent=list(self.bars)[-5:]
        buys=sum(x["buys"] for x in recent); sells=sum(x["sells"] for x in recent)
        near=price<=p["floor"]*(1+p["tolerance"]*1.5)
        rebound=price>rows[-2]["close"] and price>p["floor"]*1.001
        if near and rebound and buys>sells:
            self.state["position"]={"entry_price":price,"entry_time":time.time(),
                "budget_sol":self.budget_sol,"units":self.budget_sol/price,
                "support_floor":p["floor"],"adaptive_stop":max(p["floor"]-p["stop_buffer"],price*0.5),
                "timeframe_seconds":seconds}
            return {"action":"BUY","reason":"repeated_support_touch_confirmed_bounce",
                "position":dict(self.state["position"]),"pattern":p,
                "paper_only":True,"live_order_submitted":False}
        return {"action":"HOLD","reason":"waiting_for_next_support_bounce","pattern":p,
            "near_floor":near,"rebound_confirmed":rebound,"buy_trade_count":buys,
            "sell_trade_count":sells,"paper_only":True}
