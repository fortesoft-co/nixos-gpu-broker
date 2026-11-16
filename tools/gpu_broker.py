#!/usr/bin/env python3
"""gpu-broker: make room on a shared GPU by freeing services that are idle.

Several services keep models resident in GPU memory long after they last
used them. gpu-broker is called right before something needs memory (a
model load, a solo profile), works out who is holding the GPU, and asks
the idle holders to let go — lowest priority first — until the requested
amount is free. It never interrupts a busy service: when only busy
holders are left it waits for them, up to a timeout.

Stateless by design: every run reads the GPU and the services afresh.
Concurrent runs are serialised by a lock file, so two requesters never
free the same memory twice.

Contract
--------
config (JSON, written by the NixOS module):
  gpu             nvidia-smi device index
  marginMiB       headroom kept on top of every request
  timeoutSeconds  how long make-room waits on busy holders
  settleSeconds   how long a free is given to show up in nvidia-smi
  lockFile        path of the serialising lock
  services.<name> {kind, unit, url, priority, needMiB, floorMiB}
                  kind: llama-cpp | comfyui | breeze-tts
                  priority: higher keeps its memory longer
                  floorMiB: what a holder keeps however idle (a CUDA
                  context); a holder at or below it is not asked

holders: nvidia-smi compute processes, mapped to a service by the
systemd unit in /proc/<pid>/cgroup. Processes outside every configured
unit are reported but never touched.

kinds:
  breeze-tts  one holder. busy/idle_seconds from GET /health; freed with
              POST /v1/unload (409 = busy, nothing happens)
  comfyui     one holder. busy when GET /queue has running or pending
              work; freed with POST /free {unload_models, free_memory},
              which ComfyUI applies between jobs
  llama-cpp   one holder per model instance of the router. state from
              the router's GET /models (an instance's port is in its
              args, and matches its process's --port); a loaded model is
              busy while any slot of GET <instance>/slots is processing,
              asked of the instance directly because anything sent
              through the router naming a model loads it; sleeping models
              are idle; freed with POST /models/unload {model}

requester: --for <service> or --for <service>:<model>. The requester's
own holders are never freed — except the other models of a llama-cpp
requester, which are candidates like anything else.

exit codes: 0 room made (or already there), 1 usage/config error,
2 not enough memory and nothing idle left to free, 3 timed out waiting
for busy holders.
"""

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

# test seams: a fake nvidia-smi and a fake /proc
NVIDIA_SMI = os.environ.get("GPU_BROKER_NVIDIA_SMI", "nvidia-smi")
PROC = os.environ.get("GPU_BROKER_PROC", "/proc")

HTTP_TIMEOUT = 5


def log(msg):
    print(f"gpu-broker: {msg}", file=sys.stderr, flush=True)


# ── GPU ──


def smi(cfg, *query):
    out = subprocess.run(
        [NVIDIA_SMI, "-i", str(cfg["gpu"]), *query, "--format=csv,noheader,nounits"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [[c.strip() for c in line.split(",")] for line in out.splitlines() if line.strip()]


def gpu_memory(cfg):
    total, used, free = (int(x) for x in smi(cfg, "--query-gpu=memory.total,memory.used,memory.free")[0])
    return {"total": total, "used": used, "free": free}


def gpu_processes(cfg):
    procs = {}
    for row in smi(cfg, "--query-compute-apps=pid,used_memory"):
        try:
            procs[int(row[0])] = int(row[1])
        except (ValueError, IndexError):
            continue
    return procs


def unit_of(pid):
    try:
        with open(f"{PROC}/{pid}/cgroup") as f:
            for line in f:
                path = line.rstrip("\n").split(":", 2)[-1]
                for part in reversed(path.split("/")):
                    if part.endswith((".service", ".scope")):
                        return part
    except OSError:
        pass
    return None


def cmdline_of(pid):
    try:
        with open(f"{PROC}/{pid}/cmdline", "rb") as f:
            return [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
    except OSError:
        return []


def flag_value(args, flag):
    for i, a in enumerate(args[:-1]):
        if a == flag:
            return args[i + 1]
    return None


# ── HTTP ──


def http(method, url, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        return e.code, None


# ── holders ──


class Holder:
    """One freeable thing on the GPU: a service, or one model of a router."""

    def __init__(self, service, svc, model=None, pids=()):
        self.service = service
        self.svc = svc
        self.model = model
        self.pids = set(pids)
        self.mib = 0
        self.busy = False
        self.idle_seconds = None
        self.state = None

    @property
    def name(self):
        return f"{self.service}:{self.model}" if self.model else self.service

    def free(self):
        kind, url = self.svc["kind"], self.svc["url"].rstrip("/")
        if kind == "breeze-tts":
            status, _ = http("POST", f"{url}/v1/unload", {})
        elif kind == "comfyui":
            status, _ = http("POST", f"{url}/free", {"unload_models": True, "free_memory": True})
        elif kind == "llama-cpp":
            status, _ = http("POST", f"{url}/models/unload", {"model": self.model})
        else:
            return False
        return status == 200


def survey(cfg, skip=None):
    """Every holder of the configured services, plus unmanaged processes.

    skip names a service whose own state is not asked for: a requester
    calling from a pre-load hook may be holding the very lock its status
    endpoint needs, and its holders are never freed anyway."""
    procs = gpu_processes(cfg)
    by_unit = {}
    for pid in procs:
        by_unit.setdefault(unit_of(pid), []).append(pid)

    holders, claimed = [], set()
    for name, svc in cfg["services"].items():
        pids = by_unit.get(svc["unit"], [])
        claimed.update(pids)
        if name == skip:
            continue
        try:
            if svc["kind"] == "llama-cpp":
                holders += llama_holders(name, svc, pids, procs)
                continue
            h = Holder(name, svc, pids=pids)
            h.mib = sum(procs[p] for p in pids)
            if not pids:
                continue
            url = svc["url"].rstrip("/")
            # an answer that cannot be read counts as busy: never free what might be working
            if svc["kind"] == "breeze-tts":
                code, health = http("GET", f"{url}/health")
                if code != 200 or not isinstance(health, dict):
                    h.busy = True
                else:
                    h.state = "loaded" if health.get("loaded", True) else "unloaded"
                    # a server without the field still refuses /v1/unload while busy
                    h.busy = bool(health.get("busy", False))
                    h.idle_seconds = health.get("idle_seconds")
            elif svc["kind"] == "comfyui":
                code, queue = http("GET", f"{url}/queue")
                if code != 200 or not isinstance(queue, dict):
                    h.busy = True
                else:
                    h.busy = bool(queue.get("queue_running") or queue.get("queue_pending"))
            holders.append(h)
        except (OSError, ValueError) as e:
            # an unreachable service cannot be asked to free anything, and is not guessed at
            log(f"{name}: not reachable ({e}), left alone")
    unmanaged = {p: m for p, m in procs.items() if p not in claimed}
    return holders, unmanaged


def llama_holders(name, svc, pids, procs):
    url = svc["url"].rstrip("/")
    _, models = http("GET", f"{url}/models")
    by_port = {flag_value(cmdline_of(p), "--port"): p for p in pids}
    out = []
    for m in (models or {}).get("data", []):
        st = m.get("status") or {}
        state = st.get("value")
        if state in (None, "unloaded"):
            continue
        port = flag_value(st.get("args") or [], "--port")
        pid = by_port.get(port)
        h = Holder(name, svc, model=m["id"], pids=[pid] if pid else [])
        h.state = state
        h.mib = procs.get(pid, 0)
        if state == "loading":
            h.busy = True
        elif state == "loaded" and port:
            # straight to the instance: through the router, naming a model loads it
            host = re.sub(r"^(https?://[^:/]+).*$", r"\1", url)
            try:
                code, slots = http("GET", f"{host}:{port}/slots")
                h.busy = code != 200 or not isinstance(slots, list) or any(s.get("is_processing") for s in slots)
            except (OSError, ValueError):
                h.busy = True  # cannot tell, so do not touch it
        out.append(h)
    return out


# ── commands ──


def parse_requester(cfg, spec):
    service, _, model = spec.partition(":")
    if service not in cfg["services"]:
        raise SystemExit(f"gpu-broker: unknown service '{service}' (configured: {', '.join(cfg['services'])})")
    return service, model or None


def is_requester(h, req_service, req_model):
    if h.service != req_service:
        return False
    if h.svc["kind"] == "llama-cpp" and req_model is not None:
        return h.model == req_model
    return True


def order(holders):
    # lowest priority first; among equals the one idle longest, then the biggest
    return sorted(
        holders,
        key=lambda h: (h.svc["priority"], -(h.idle_seconds or 0), -h.mib),
    )


def floor_of(h):
    return h.svc.get("floorMiB") or 0


def settle(cfg, h):
    """Give a free time to show up: the holder's processes shrink or go away."""
    deadline = time.monotonic() + cfg["settleSeconds"]
    while time.monotonic() < deadline:
        procs = gpu_processes(cfg)
        now = sum(procs.get(p, 0) for p in h.pids)
        if now <= max(h.mib // 2, floor_of(h)):
            return now
        time.sleep(0.5)
    return sum(gpu_processes(cfg).get(p, 0) for p in h.pids)


def make_room(cfg, args):
    req_service, req_model = parse_requester(cfg, args.for_)
    svc = cfg["services"][req_service]
    need = args.need if args.need is not None else svc.get("needMiB")
    if need is None and not args.all:
        raise SystemExit(f"gpu-broker: give --need or --all, or set needMiB for '{req_service}'")
    want = None if args.all else need + cfg["marginMiB"]
    timeout = args.timeout if args.timeout is not None else cfg["timeoutSeconds"]
    deadline = time.monotonic() + timeout
    tried = set()  # a holder that refused (busy after all) is not asked again this run

    while True:
        mem = gpu_memory(cfg)
        if want is not None and mem["free"] >= want:
            log(f"{mem['free']} MiB free, {want} MiB wanted for {args.for_}: ok")
            return 0
        # a llama-cpp requester's router is still asked, for its other models
        holders, _ = survey(cfg, skip=None if svc["kind"] == "llama-cpp" else req_service)
        cands = [h for h in holders if not is_requester(h, req_service, req_model) and h.state != "unloaded"]
        idle = [h for h in order(cands) if not h.busy and h.name not in tried and h.mib > floor_of(h)]
        busy = [h for h in cands if h.busy]

        for h in idle:
            if want is not None and gpu_memory(cfg)["free"] >= want:
                break
            tried.add(h.name)
            if h.free():
                left = settle(cfg, h)
                log(f"freed {h.name} (priority {h.svc['priority']}): {h.mib} -> {left} MiB")
            else:
                log(f"{h.name} declined (busy), skipped")

        mem = gpu_memory(cfg)
        if want is not None and mem["free"] >= want:
            log(f"{mem['free']} MiB free, {want} MiB wanted for {args.for_}: ok")
            return 0
        if want is None and not busy and not [h for h in idle if h.name not in tried]:
            log(f"every idle holder freed, {mem['free']} MiB free for {args.for_}")
            return 0
        if not busy:
            log(f"only {mem['free']} MiB free, {want} MiB wanted, and nothing idle left to free")
            return 2
        if time.monotonic() >= deadline:
            log(f"timed out after {timeout} s waiting on busy: {', '.join(h.name for h in busy)}")
            return 3
        time.sleep(1)


def status(cfg, args):
    mem = gpu_memory(cfg)
    holders, unmanaged = survey(cfg)
    if args.json:
        print(json.dumps({
            "memory": mem,
            "holders": [
                {"name": h.name, "mib": h.mib, "busy": h.busy, "state": h.state,
                 "idle_seconds": h.idle_seconds, "priority": h.svc["priority"]}
                for h in holders
            ],
            "unmanaged": [{"pid": p, "mib": m, "unit": unit_of(p)} for p, m in unmanaged.items()],
        }, indent=2))
        return 0
    print(f"GPU {cfg['gpu']}: {mem['used']} / {mem['total']} MiB used, {mem['free']} MiB free")
    for h in sorted(holders, key=lambda h: -h.svc["priority"]):
        what = "busy" if h.busy else "idle"
        extra = f", idle {h.idle_seconds} s" if h.idle_seconds else ""
        print(f"  {h.name:<50} {h.mib:>6} MiB  {what}{extra}  [{h.state or '-'}, priority {h.svc['priority']}]")
    for p, m in sorted(unmanaged.items(), key=lambda x: -x[1]):
        print(f"  {'(unmanaged) ' + (unit_of(p) or str(p)):<50} {m:>6} MiB")
    return 0


def locked(cfg, fn):
    path = cfg["lockFile"]
    with open(path, "a") as f:
        deadline = time.monotonic() + cfg["timeoutSeconds"]
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    log("timed out waiting for another gpu-broker run")
                    return 3
                time.sleep(0.2)
        return fn()


def main(argv=None):
    p = argparse.ArgumentParser(prog="gpu-broker", description="Make room on a shared GPU by freeing idle services.")
    p.add_argument("--config", default=os.environ.get("GPU_BROKER_CONFIG", "/etc/gpu-broker/config.json"))
    sub = p.add_subparsers(dest="cmd", required=True)
    mr = sub.add_parser("make-room", help="free idle holders until enough memory is free")
    mr.add_argument("--for", dest="for_", required=True, metavar="SERVICE[:MODEL]")
    g = mr.add_mutually_exclusive_group()
    g.add_argument("--need", type=int, metavar="MIB", help="memory wanted, MiB (default: the service's needMiB)")
    g.add_argument("--all", action="store_true", help="free every idle holder other than the requester")
    mr.add_argument("--timeout", type=int, metavar="SECONDS", help="wait on busy holders this long")
    st = sub.add_parser("status", help="who holds the GPU, busy or idle")
    st.add_argument("--json", action="store_true")
    args = p.parse_args(argv)

    try:
        with open(args.config) as f:
            cfg = json.load(f)
    except (OSError, ValueError) as e:
        log(f"cannot read {args.config}: {e}")
        return 1
    try:
        if args.cmd == "status":
            return status(cfg, args)
        return locked(cfg, lambda: make_room(cfg, args))
    except subprocess.CalledProcessError as e:
        log(f"nvidia-smi failed: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
