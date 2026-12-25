"""Shares the balances while a run is still going.

  python live_status.py            print the current balances
  python live_status.py --share    push them to the `live-balances` branch every 10 minutes
  python live_status.py --final    push once more, marked as finished

The branch only ever holds one commit (status.json + README.md), so it never clashes with
the results saved on main. Normally started by the GitHub workflow.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

import bot

EVERY_SECONDS = 600
SNAPSHOT = os.path.join(tempfile.gettempdir(), "paper_bot_run_start.json")


def now():
    return datetime.now(timezone.utc)


def balances(data_dir=None):
    base = bot.load_config()
    out = []
    for s in base["strategies"]:
        if not s.get("live", True):
            continue
        path = os.path.join(data_dir or base["data_dir"], s["name"], "paper_state.json")
        try:
            with open(path) as f:
                st = json.load(f)
        except FileNotFoundError:
            st = {"balance": base["starting_paper_balance"], "positions": [], "trades": []}
        in_trades = sum(p["cost"] + p["entry_fee"] for p in st["positions"])
        out.append({"name": s["name"], "balance": round(st["balance"] + in_trades, 2),
                    "trades": len(st["trades"]), "wins": sum(t["pnl"] > 0 for t in st["trades"]),
                    "open_trades": len(st["positions"])})
    return out


def run_start(minutes=330):
    """Balances when this run began, remembered in a temp file the first time it is asked for."""
    if not os.path.exists(SNAPSHOT):
        t = now()
        with open(SNAPSHOT, "w") as f:
            json.dump({"started": t.isoformat(timespec="seconds"),
                       "ends_about": (t + timedelta(minutes=minutes)).isoformat(timespec="seconds"),
                       "versions": {v["name"]: v for v in balances()}}, f)
    with open(SNAPSHOT) as f:
        return json.load(f)


def status(start, finished=False):
    rows = balances()
    for v in rows:
        was = start["versions"].get(v["name"], v)
        v["change_this_run"] = round(v["balance"] - was["balance"], 2)
        v["trades_this_run"] = v["trades"] - was["trades"]
    rows.sort(key=lambda v: -v["balance"])
    return {"updated": now().isoformat(timespec="seconds"), "run_id": os.environ.get("GITHUB_RUN_ID"),
            "run_started": start["started"], "run_ends_about": start["ends_about"],
            "finished": finished, "versions": rows}


def table(st):
    out = [f"# {'Final' if st['finished'] else 'Live'} paper balances", "",
           f"Updated {st['updated']}. Run started {st['run_started']}"
           + (" and has finished." if st["finished"] else f", ends about {st['run_ends_about']}."), "",
           "| Version | Balance | This run | Trades | Wins | Open now |", "|---|---|---|---|---|---|"]
    out += [f"| {v['name']} | ${v['balance']:,.2f} | {v['change_this_run']:+,.2f} | {v['trades']} "
            f"| {v['wins']} | {v['open_trades']} |" for v in st["versions"]]
    return "\n".join(out) + "\n\nMoney in open trades is counted at what was paid for it.\n"


def push(st, branch="live-balances", remote="origin"):
    """One parentless commit, made without touching the working copy or its index."""
    def git(*args, text):
        return subprocess.run(["git", *args], input=text, capture_output=True, text=True,
                              check=True, timeout=60).stdout.strip()
    files = {"README.md": table(st), "status.json": json.dumps(st, indent=2) + "\n"}
    blobs = "".join(f"100644 blob {git('hash-object', '-w', '--stdin', text=c)}\t{n}\n"
                    for n, c in files.items())
    tree = git("mktree", text=blobs)
    who = ["-c", "user.name=paper-bot", "-c", "user.email=paper-bot@users.noreply.github.com"]
    commit = git(*who, "commit-tree", tree, "-m", f"balances {st['updated']}", text="")
    git("push", "--force", remote, f"{commit}:refs/heads/{branch}", text="")


def main():
    if "--share" not in sys.argv and "--final" not in sys.argv:
        print(table(status({"started": "?", "ends_about": "?", "versions": {}})))
        return
    start = run_start(float(os.environ.get("RUN_MINUTES") or 330))
    while True:
        try:
            push(status(start, finished="--final" in sys.argv))
        except (subprocess.SubprocessError, OSError, ValueError) as e:
            print(f"{now():%H:%M} could not share balances: {e} {getattr(e, 'stderr', '')}", flush=True)
        if "--final" in sys.argv:
            return
        time.sleep(EVERY_SECONDS)


if __name__ == "__main__":
    main()
