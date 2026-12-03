#!/usr/bin/env python3
"""Resumable copy for huge files through the time-limited shell: rcopy.py SRC DST [budget_s]. Re-run until it prints DONE."""
import sys, os, time
src, dst = sys.argv[1], sys.argv[2]; budget = float(sys.argv[3]) if len(sys.argv) > 3 else 150
part = dst + ".part"; total = os.path.getsize(src); done = os.path.getsize(part) if os.path.exists(part) else 0
if os.path.exists(dst) and os.path.getsize(dst) == total: print("DONE (already)", dst); sys.exit(0)
t0 = time.time()
with open(src, "rb") as f, open(part, "ab") as g:
    f.seek(done)
    while done < total and time.time() - t0 < budget:
        b = f.read(64 << 20)
        if not b: break
        g.write(b); done += len(b)
    g.flush(); os.fsync(g.fileno())
if done >= total:
    os.replace(part, dst); print(f"DONE {dst}  {total/1e9:.2f} GB")
else:
    print(f"RESUME {done/1e9:.2f}/{total/1e9:.2f} GB  ({done/1e6/(time.time()-t0):.0f} MB/s this call)"); sys.exit(3)
