import json, logging, os, threading, time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import requests

logging.basicConfig(level=os.getenv("LOG_LEVEL","INFO").upper(), format="%(asctime)s %(levelname)s %(message)s")
log=logging.getLogger("spot-paper")
if os.getenv("TRADING_MODE","paper").lower() != "paper":
    raise SystemExit("FAIL-CLOSED: this worker supports PAPER mode only.")
API="https://api.coinbase.com/api/v3/brokerage"
PRODUCTS=["BTC-USD","ETH-USD","SOL-USD","XRP-USD","LTC-USD"]
STATE_PATH=Path(os.getenv("STATE_PATH","/data/paper_state.json"))
SCAN=max(15,int(os.getenv("SCAN_INTERVAL_SECONDS","15")))
START=float(os.getenv("PAPER_START_BALANCE","1000"))
MAX_EXPOSURE=float(os.getenv("MAX_OPEN_EXPOSURE_USD","100"))
MAX_POSITION=float(os.getenv("MAX_POSITION_USD","3"))
MAX_POSITIONS=int(os.getenv("MAX_OPEN_POSITIONS","5"))
FEE=float(os.getenv("PAPER_FEE_RATE","0.006"))
STOP=float(os.getenv("STOP_LOSS_PCT","0.008"))
TARGET=float(os.getenv("TAKE_PROFIT_PCT","0.016"))
lock=threading.RLock()
stats={"started_at":datetime.now(timezone.utc).isoformat(),"cycles":0,"last_scan":None,"last_error":None}
session=requests.Session()
session.headers.update({"User-Agent":"IsolatedSpotPaperBot/1.0"})

def now(): return datetime.now(timezone.utc).isoformat()
def initial():
    return {"mode":"paper","starting_balance":START,"cash":START,"positions":{},"trades":[],"realized_pnl":0.0,"fees_paid":0.0,"last_candle":{},"created_at":now()}
def save(s):
    STATE_PATH.parent.mkdir(parents=True,exist_ok=True)
    tmp=STATE_PATH.with_suffix(".tmp"); tmp.write_text(json.dumps(s,indent=2)); tmp.replace(STATE_PATH)
def load():
    STATE_PATH.parent.mkdir(parents=True,exist_ok=True)
    if not STATE_PATH.exists():
        s=initial(); save(s); return s
    s=json.loads(STATE_PATH.read_text())
    if s.get("mode")!="paper" or not isinstance(s.get("positions"),dict) or not isinstance(s.get("trades"),list):
        raise RuntimeError("Paper ledger failed safety validation; refusing to reset or trade.")
    return s
state=load()

def api(path,params=None):
    r=session.get(API+path,params=params,timeout=12); r.raise_for_status(); return r.json()
def candles(product):
    data=api(f"/market/products/{product}/candles",{" granularity":"ONE_MINUTE","limit":60})
    rows=data.get("candles",[])
    return sorted(rows,key=lambda x:int(x["start"]))
def price(product):
    d=api(f"/market/products/{product}",None)
    return float(d["price"])

def ema(vals,n):
    if len(vals)<n: return None
    k=2/(n+1); v=sum(vals[:n])/n
    for x in vals[n:]: v=x*k+v*(1-k)
    return v
def signal(rows):
    # API returns completed/current candles; omit newest potentially incomplete candle.
    if len(rows)<30: return False, None
    done=rows[:-1]
    closes=[float(x["close"]) for x in done]
    highs=[float(x["high"]) for x in done]
    vols=[float(x["volume"]) for x in done]
    fast=ema(closes[-20:],9); slow=ema(closes[-30:],21)
    avg=sum(vols[-11:-1])/10
    ok=bool(fast and slow and fast>slow and closes[-1]>max(highs[-11:-1]) and avg>0 and vols[-1]>=avg*1.15)
    return ok, str(done[-1]["start"])

def exposure(s):
    return sum(float(p["qty"])*float(p["mark"]) for p in s["positions"].values())
def close_pos(s,product,px,reason):
    p=s["positions"].pop(product)
    gross=(px-float(p["entry"]))*float(p["qty"])
    fee=(px*float(p["qty"])+float(p["entry"])*float(p["qty"]))*FEE
    net=gross-fee
    s["cash"]+=px*float(p["qty"])-px*float(p["qty"])*FEE
    s["realized_pnl"]+=net; s["fees_paid"]+=fee
    s["trades"].append({"time":now(),"product":product,"side":"SELL","qty":p["qty"],"price":px,"reason":reason,"gross_pnl":gross,"fees":fee,"net_pnl":net})
    log.info("PAPER_SELL product=%s reason=%s net_pnl=%.6f",product,reason,net)
def cycle():
    with lock:
        for product in PRODUCTS:
            rows=candles(product)
            if len(rows)<30: continue
            px=float(rows[-1]["close"])
            pos=state["positions"].get(product)
            if pos:
                pos["mark"]=px
                move=px/float(pos["entry"])-1
                if move<=-STOP: close_pos(state,product,px,"stop_loss")
                elif move>=TARGET: close_pos(state,product,px,"take_profit")
                continue
            buy,stamp=signal(rows)
            if not buy or state["last_candle"].get(product)==stamp: continue
            if len(state["positions"])>=MAX_POSITIONS or exposure(state)+MAX_POSITION>MAX_EXPOSURE: continue
            notional=min(MAX_POSITION,state["cash"]/(1+FEE))
            if notional<1: continue
            qty=notional/px; fee=notional*FEE
            state["cash"]-=notional+fee
            state["fees_paid"]+=fee
            state["positions"][product]={"entry":px,"mark":px,"qty":qty,"opened_at":now(),"notional":notional}
            state["last_candle"][product]=stamp
            state["trades"].append({"time":now(),"product":product,"side":"BUY","qty":qty,"price":px,"notional":notional,"fee":fee})
            log.info("PAPER_BUY product=%s notional=%.2f price=%.8f",product,notional,px)
        save(state)
        stats["cycles"]+=1; stats["last_scan"]=now(); stats["last_error"]=None
        log.info("PAPER_STATUS cycles=%s trades=%s positions=%s cash=%.2f realized_net=%.4f fees=%.4f",stats["cycles"],len(state["trades"]),len(state["positions"]),state["cash"],state["realized_pnl"],state["fees_paid"])

def loop():
    while True:
        started=time.time()
        try: cycle()
        except Exception as e:
            stats["last_error"]=str(e); log.exception("scan failed; no trade submitted")
        time.sleep(max(1,SCAN-(time.time()-started)))

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ("/health","/status"):
            self.send_response(404); self.end_headers(); return
        with lock:
            result={"ok":True,"mode":"paper","stats":stats,"cash":state["cash"],"realized_net_pnl":state["realized_pnl"],"fees_paid":state["fees_paid"],"open_positions":state["positions"],"trade_events":len(state["trades"])}
        body=json.dumps(result).encode()
        self.send_response(200); self.send_header("Content-Type","application/json"); self.send_header("Content-Length",str(len(body))); self.end_headers(); self.wfile.write(body)
    def log_message(self,*args): pass

threading.Thread(target=loop,daemon=True).start()
port=int(os.getenv("PORT","8080"))
HTTPServer(("0.0.0.0",port),Handler).serve_forever()
