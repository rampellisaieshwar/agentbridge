#!/usr/bin/env python3
"""Run every test suite, and after each one check that the REAL tmux server was not touched.

A placeholder session (not ab-*, so the bridge ignores it) is started on the user's default tmux
server; after each suite it must still be there and no real session may have gone. The first suite
that breaks that is named, and the run stops. The placeholder is removed at the end.
Full output of each suite: .ab-test/logs/<suite>.log
Run: .venv/bin/python tests/run_all.py [name-filter]"""
import glob, os, subprocess, sys, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_TMPDIR")}  # the real server
SENTINEL = "zz-agentbridge-test-guard"
LOGS = os.path.join(ROOT, ".ab-test", "logs")  # each suite's full output


def real(*args):
    return subprocess.run(["tmux", *args], capture_output=True, text=True, env=ENV)


def sessions():
    r = real("list-sessions", "-F", "#{session_name}")
    return set(r.stdout.split()) if r.returncode == 0 else set()


def main():
    only = sys.argv[1] if len(sys.argv) > 1 else ""
    real("new-session", "-d", "-s", SENTINEL, "sleep 86400")
    before = sessions()
    if SENTINEL not in before:
        sys.exit("could not start the guard session on the real tmux server")
    results = []
    try:
        for path in sorted(glob.glob(os.path.join(ROOT, "tests", "test_*.py"))):
            name = os.path.basename(path)
            if only not in name:
                continue
            start = time.time()
            r = subprocess.run([sys.executable, path], capture_output=True, text=True, timeout=1800,
                               env={"AB_SERVER_APART": "0",  # stand-in agents live in this folder: no macOS permission questions
                                    **{k: v for k, v in os.environ.items() if k != "TMUX"}})  # never the server this runs in
            os.makedirs(LOGS, exist_ok=True)
            with open(os.path.join(LOGS, name[:-3] + ".log"), "w") as f:
                f.write(r.stdout + r.stderr)
            tail = [line for line in (r.stdout + r.stderr).splitlines() if line.strip()][-1:] or ["(no output)"]
            now = sessions()
            lost = before - now
            results.append((name, r.returncode, tail[0], time.time() - start))
            print(f"{'ok ' if r.returncode == 0 else 'FAIL'} {name:24} {tail[0][:70]}  ({time.time() - start:.0f}s)",
                  flush=True)
            if lost:
                print(f"\n!!! {name} ENDED REAL tmux SESSIONS: {sorted(lost)}. Stopping.", flush=True)
                return 2
            before = now | {SENTINEL}
    finally:
        real("kill-session", "-t", "=" + SENTINEL)
    failed = [n for n, code, _, _ in results if code]
    print(f"\n{len(results) - len(failed)}/{len(results)} suites passed; real tmux untouched."
          + (f" Failed: {failed}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
