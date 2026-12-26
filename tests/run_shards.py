"""Run the regular suite as parallel shard processes on one machine (timing probe)."""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

count = int(sys.argv[1])
logs = Path(tempfile.mkdtemp(prefix="shards-"))
started = time.monotonic()
running = {}
for index in range(count):
    env = {**os.environ, "AGENTS_TEST_SHARD_COUNT": str(count), "AGENTS_TEST_SHARD_INDEX": str(index)}
    out = open(logs / f"{index}.log", "wb")
    running[index] = subprocess.Popen(
        [sys.executable, "-B", "-m", "pytest", "tests/", "-p", "tests.ci_shard", *sys.argv[2:]],
        env=env, stdout=out, stderr=subprocess.STDOUT)
codes, last = {}, 0.0
while running:
    for index, process in list(running.items()):
        if process.poll() is not None:
            codes[index] = process.returncode
            print(f"shard {index}/{count} exit {process.returncode} after {time.monotonic() - started:.0f}s", flush=True)
            del running[index]
    if time.monotonic() - last > 300:
        last = time.monotonic()
        print(f"{last - started:.0f}s: running {sorted(running)}", flush=True)
    time.sleep(1)
try:
    import resource
    print("largest child, ru_maxrss:", resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)
except ImportError:
    pass
for index in range(count):
    print(f"::group::shard {index}/{count}, exit {codes[index]}", flush=True)
    sys.stdout.buffer.write((logs / f"{index}.log").read_bytes())
    print("::endgroup::", flush=True)
sys.exit(1 if any(codes.values()) else 0)
