"""One-time startup hook: repair /data state, then exec the unchanged worker.

Without --apply it only prints the current state. No network, no transactions.
"""
import copy, hashlib, json, os, shutil, sys, traceback
from datetime import datetime, timezone

APPLY = "--apply" in sys.argv
LIVE = "/data/pumpfun_live_strategy_state.json"
EXEC = "/data/pumpfun_live_state.json"
PAPER = "/data/pumpfun_paper_state.json"
LIVE_MINT = "HMs5brL7VhRQR5hsFTfy8B271ouRVqdJLMz8Nw7v4Zdj"
LIVE_SIG = "5ngbinCFDBLLikWnP1MENjHBraPGXSADSysidS4SniMKwVBQnEdwaVJZzERVsdsDtZJPDR8jYvyAJTHGxzcGDLNo"
EXEC_KEY = "recovery-sell:" + LIVE_MINT + ":2026-12-27"
PAPER_MINT = "CUELmewwjVUBgfhjt6vNwHHym2KJ3UHpVT9jsMhnUZD3"
REASON = "user-authorized abandonment; token left in wallet"


def say(label, value):
    print("ABANDON REPAIR " + label + ": " + json.dumps(value, sort_keys=True), flush=True)


def load(path):
    with open(path, "rb") as f:
        raw = f.read()
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(path + " is not an object")
    return data, hashlib.sha256(raw).hexdigest()[:16]


def pnl(paper):
    return round(sum(float(t.get("realized_pnl_sol", 0)) for t in paper["trades"]
                     if t.get("status") == "paper_sold"), 12)


def describe(live, execution, paper):
    say("LIVE", {k: v for k, v in live.items() if k != "seen_mints"})
    say("EXEC", execution)
    say("PAPER", {"keys": sorted(paper), "positions": paper.get("positions"),
                  "cash_sol": paper.get("cash_sol"), "realized_pnl_sol": pnl(paper),
                  "trades": len(paper.get("trades", [])), "trade_tail": paper.get("trades", [])[-2:],
                  "seen": len(paper.get("seen_mints", [])),
                  "abandoned": paper.get("abandoned_positions", [])})


def plan(live, execution, paper, now):
    """Return the repaired copies, or raise if anything is not exactly as expected."""
    new_live, new_exec, new_paper = map(copy.deepcopy, (live, execution, paper))
    changed = []

    position = live.get("position")
    pending = live.get("pending")
    exec_pending = execution.get("pending") or {}
    if position is not None or pending is not None or exec_pending:
        if not position or (position.get("mint"), position.get("buy_signature")) != (LIVE_MINT, LIVE_SIG):
            raise ValueError("live position does not match")
        if pending is not None and (pending.get("mint"), pending.get("action"),
                                    pending.get("idempotency_key")) != (LIVE_MINT, "sell", EXEC_KEY):
            raise ValueError("unrelated live strategy pending marker")
        if set(exec_pending) - {EXEC_KEY}:
            raise ValueError("unrelated execution pending marker")
        if exec_pending and exec_pending[EXEC_KEY].get("mint") != LIVE_MINT:
            raise ValueError("execution marker mint does not match")
        new_live.setdefault("abandoned_positions", []).append(dict(
            position, status="abandoned", abandoned_at=now, abandon_reason=REASON,
            original_position=position, original_strategy_pending=pending,
            original_execution_pending=exec_pending))
        new_live["position"] = None
        new_live["pending"] = None
        changed.append(LIVE)
        if exec_pending:
            new_exec["pending"] = {}
            changed.append(EXEC)

    positions = paper.get("positions")
    if not isinstance(positions, dict):
        raise ValueError("paper positions is not an object")
    if positions:
        if list(positions) != [PAPER_MINT] or positions[PAPER_MINT].get("mint") != PAPER_MINT:
            raise ValueError("paper position does not match")
        original = positions[PAPER_MINT]
        new_paper.setdefault("abandoned_positions", []).append(dict(
            original, status="abandoned", abandoned_at=now, abandon_reason=REASON,
            original_position=original))
        new_paper["positions"] = {}
        changed.append(PAPER)

    assert pnl(new_paper) == pnl(paper)
    for key in ("cash_sol", "trades", "seen_mints", "creator_wallets"):
        assert new_paper.get(key) == paper.get(key)
    for key in ("day", "spent_sol", "completed"):
        assert new_exec.get(key) == execution.get(key)
    for state in (new_live, new_exec, new_paper):
        json.dumps(state, allow_nan=False)
    return new_live, new_exec, new_paper, changed


def write(path, state, stamp):
    backup = path + ".backup-" + stamp
    shutil.copy2(path, backup)
    with open(path, "rb") as a, open(backup, "rb") as b:
        assert a.read() == b.read()
    temporary = path + ".repair.tmp"
    with open(temporary, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temporary, path)
    say("BACKUP", backup)


def slot_test(paper):
    """In-memory create event against the on-disk paper state. Never saved."""
    from pumpfun_paper import process_event
    event = {"txType": "create", "mint": "RepairSlotTest" + "1" * 30,
             "traderPublicKey": "RepairSlotTestCreator" + "1" * 23,
             "marketCapSol": 30, "vSolInBondingCurve": 30}
    return process_event(event, copy.deepcopy(paper))


def main():
    enabled = os.environ.get("PUMP_FUN_LIVE_TRADING_ENABLED", "").strip().lower() == "true"
    say("MODE", {"apply": APPLY, "live_enabled": enabled})
    (live, h1), (execution, h2), (paper, h3) = load(LIVE), load(EXEC), load(PAPER)
    say("SHA", {"live": h1, "exec": h2, "paper": h3})
    describe(live, execution, paper)
    now = datetime.now(timezone.utc).isoformat()
    new_live, new_exec, new_paper, changed = plan(live, execution, paper, now)
    say("PLAN", {"changed": changed, "slot_test_before": slot_test(paper),
                 "slot_test_after": slot_test(new_paper)})
    if not APPLY:
        return
    if enabled:
        raise ValueError("live trading is enabled; refusing to free the slot")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    new = {LIVE: new_live, EXEC: new_exec, PAPER: new_paper}
    for path in changed:
        write(path, new[path], stamp)
    (live, _), (execution, _), (paper, _) = load(LIVE), load(EXEC), load(PAPER)
    describe(live, execution, paper)
    say("RESULT", {"live_position": live.get("position"), "live_pending": live.get("pending"),
                   "exec_pending": execution.get("pending"),
                   "paper_open_positions": len(paper["positions"]),
                   "realized_pnl_sol": pnl(paper), "cash_sol": paper["cash_sol"],
                   "slot_test": slot_test(paper), "written": changed})


if __name__ == "__main__":
    try:
        main()
    except BaseException as error:
        say("STOPPED", {"error": repr(error), "trace": traceback.format_exc()[-600:]})
    os.execvp("python", ["python", "worker.py"])
