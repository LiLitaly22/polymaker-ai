"""Standalone Railway entrypoint for the public-wallet paper mirror.

Paper-only: this process polls public Solana Tracker data and writes simulated
positions to its own persistent /data volume. It never signs or submits trades.
"""
import time

from wallet_mirror_paper import start_monitor

if __name__ == "__main__":
    monitor = start_monitor()
    if monitor is None:
        raise SystemExit("Wallet mirror did not start; check required environment variables.")
    while monitor.is_alive():
        time.sleep(5)
    raise SystemExit("Wallet mirror monitor stopped unexpectedly.")
