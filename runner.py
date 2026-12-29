"""Run ClaudeRunner without the dashboard.

    python runner.py              # watch every channel
    python runner.py ch1 ch3      # watch only these channels

Settings (auto-disconnect, admin, ...) come from config.json, same as the
dashboard. Exits when every watcher has stopped, or on Ctrl+C.
"""
import sys
import time

from claude_runner.manager import RunnerManager


def main(names):
    manager = RunnerManager()
    unknown = [n for n in names if n not in manager.channels]
    if unknown:
        print(f"unknown channel(s): {', '.join(unknown)}")
        return 1
    selected = [manager.channels[n] for n in (names or manager.channels)]
    seqs = {}
    for channel in selected:
        seqs[channel.name] = channel.log_seq
        channel.start()
    try:
        while any(c.watching for c in selected):
            for channel in selected:
                snap = channel.snapshot()
                new = snap["log_seq"] - seqs[channel.name]
                for line in snap["logs"][-new:] if new > 0 else []:
                    print(f"[{channel.name}] {line}")
                seqs[channel.name] = snap["log_seq"]
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("stopping…")
        for channel in selected:
            channel.stop("Ctrl+C", kill=True)
        for channel in selected:
            channel.join(15)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
