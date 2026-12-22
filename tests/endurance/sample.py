"""Read-only sample inside the isolated crawler. Exclude crashpad helpers from orphan renderers."""
from __future__ import annotations

import json
from pathlib import Path
import time

cg = Path("/sys/fs/cgroup")
processes = []
zombies = []
for p in Path("/proc").glob("[0-9]*"):
    try:
        name = (p/"comm").read_text().strip()
        state, ppid = (p/"stat").read_text().rsplit(")", 1)[1].split()[:2]
        processes.append((name, state, int(ppid)))
        if state == "Z":
            zombies.append(p.name)
    except OSError:
        continue
cpu = dict(line.split() for line in (cg/"cpu.stat").read_text().splitlines())
print(json.dumps(dict(ts=time.time(), cpu=int(cpu["usage_usec"]), memory=int((cg/"memory.current").read_text()),
                      peaks={name: int((cg/name).read_text()) for name in ("memory.peak", "pids.peak")
                             if (cg/name).exists()},
                      zombie_ids=zombies,
                      pids=int((cg/"pids.current").read_text()), procs=len(processes),
                      chrome=sum(n=="chrome" for n,_,_ in processes),
                      crashpad=sum(n=="chrome_crashpad" for n,_,_ in processes),
                      zombies=sum(s=="Z" for _,s,_ in processes),
                      orphan_chrome=sum(n=="chrome" and pp==1 for n,_,pp in processes),
                      oom=dict(line.split() for line in (cg/"memory.events").read_text().splitlines())["oom_kill"])))
