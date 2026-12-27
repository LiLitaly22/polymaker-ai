"""Create an isolated simulated exit without touching live strategy state.

This utility copies a strategy-state JSON file to a NEW destination, then closes
only the copied position. It never submits a transaction and never edits source.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path


def simulate_exit(source: Path, destination: Path) -> dict:
    source = source.resolve()
    destination = destination.resolve()
    if source == destination:
        raise ValueError("Source and destination must be different files")
    if destination.exists():
        raise FileExistsError(f"Refusing to overwrite existing test state: {destination}")
    state = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(state, dict):
        raise ValueError("Strategy state must be a JSON object")
    if state.get("pending") is not None:
        raise ValueError("Refusing to simulate over an unresolved strategy action")
    position = state.get("position")
    if not isinstance(position, dict):
        raise ValueError("No open position exists in the source state")
    simulated_at = datetime.now(timezone.utc).isoformat()
    record = {
        "mint": position.get("mint"),
        "reason": "test_reset_simulated_exit",
        "exit_time": simulated_at,
        "status": "SIMULATED_NOT_ON_CHAIN",
        "simulated": True,
        "note": "Test-only close. No wallet transaction was created or submitted.",
    }
    state["position"] = None
    state["pending"] = None
    state["last_exit"] = record
    history = state.setdefault("simulated_exit_history", [])
    if not isinstance(history, list):
        raise ValueError("simulated_exit_history must be a list")
    history.append(record)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    temporary.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    temporary.replace(destination)
    return record


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--destination", required=True, type=Path)
    args = parser.parse_args()
    result = simulate_exit(args.source, args.destination)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
