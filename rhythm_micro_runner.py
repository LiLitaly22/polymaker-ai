"""Paper-only PumpPortal trade-stream runner for Rhythm."""
from __future__ import annotations
import asyncio,json,logging,os,sqlite3,time
from pathlib import Path
from urllib.parse import urlencode
import websockets
from rhythm_scalper import DESIGNATED_MINT
from rhythm_micro import RhythmMicroEngine
LOG=logging.getLogger("rhythm_micro")
BASE="wss://pumpportal.fun/api/data"
class Store:
    def __init__(self,path):
        path.parent.mkdir(parents=True,exist_ok=True); self.db=sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS rhythm_events(at REAL NOT NULL,mint TEXT NOT NULL,event_json TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS rhythm_decisions(id INTEGER PRIMARY KEY AUTOINCREMENT,at REAL NOT NULL,action TEXT NOT NULL,reason TEXT NOT NULL,result_json TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS rhythm_state(id INTEGER PRIMARY KEY CHECK(id=1),state_json TEXT NOT NULL)")
        self.db.commit()
    def load(self):
        row=self.db.execute("SELECT state_json FROM rhythm_state WHERE id=1").fetchone()
        return json.loads(row[0]) if row else {"position":None,"trades":[]}
    def save(self,state):
        self.db.execute("INSERT OR REPLACE INTO rhythm_state VALUES(1,?)",(json.dumps(state),)); self.db.commit()
    def record(self,mint,event,result):
        now=time.time()
        self.db.execute("INSERT INTO rhythm_events VALUES(?,?,?)",(now,mint,json.dumps(event,separators=(",",":"))))
        if result:self.db.execute("INSERT INTO rhythm_decisions(at,action,reason,result_json) VALUES(?,?,?,?)",
            (now,result.get("action","HOLD"),result.get("reason","unknown"),json.dumps(result,separators=(",",":"))))
        self.db.commit()
    def close(self):self.db.close()
async def run():
    key=os.getenv("PUMPPORTAL_API_KEY","").strip()
    if not key:raise RuntimeError("PUMPPORTAL_API_KEY missing")
    mint=DESIGNATED_MINT; state_dir=Path(os.getenv("PAPER_STATE_DIR","/data"))
    state_dir.mkdir(parents=True,exist_ok=True); store=Store(state_dir/"rhythm_scalper_paper.sqlite3")
    engine=RhythmMicroEngine(store.load(),float(os.getenv("RHYTHM_MAX_LOSS_PCT","50")),
        float(os.getenv("RHYTHM_PAPER_BUDGET_SOL","0.01")))
    uri=BASE+"?"+urlencode({"api-key":key}); delay=1
    try:
        while True:
            try:
                async with websockets.connect(uri,ping_interval=20,ping_timeout=20,close_timeout=10,max_size=1048576) as ws:
                    await ws.send(json.dumps({"method":"subscribeTokenTrade","keys":[mint]}))
                    LOG.warning("PAPER_ONLY connected mint=%s candle_windows=1-5s adaptive_stop_cap=%.1f%% live_orders=disabled",mint,engine.max_loss_pct)
                    delay=1
                    async for raw in ws:
                        try:event=json.loads(raw)
                        except (TypeError,ValueError):continue
                        if not isinstance(event,dict) or event.get("mint")!=mint:continue
                        result=engine.add_trade(event); store.record(mint,event,result); store.save(engine.state)
                        if result and result.get("action") in ("BUY","SELL"):
                            LOG.info("PAPER_ONLY RHYTHM %s reason=%s details=%s",result["action"],result.get("reason"),json.dumps(result,default=str))
            except asyncio.CancelledError:raise
            except Exception as exc:
                LOG.error("PAPER_ONLY stream disconnected error=%s",type(exc).__name__)
                await asyncio.sleep(delay); delay=min(delay*2,30)
    finally:store.save(engine.state);store.close()
def main():
    logging.basicConfig(level=os.getenv("LOG_LEVEL","INFO"),format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(run())
if __name__=="__main__":main()
