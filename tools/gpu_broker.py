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
  services.<name> {kind, unit, url, priority, needMiB, floorMiB,
                   busyCommand, freeCommand}
                  kind: llama-cpp | ollama | comfyui | breeze-tts |
                        nixos-llm | custom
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
  ollama      one holder per loaded model of GET /api/ps, matched to its
              runner process by the model's blob (FROM in POST /api/show
              against the runner's --model). Ollama does not tell whether
              a model is processing, so every model looks idle; it is
              freed with POST /api/generate {model, keep_alive: 0}, which
              Ollama defers until the model's requests are done. A model
              still holding its memory once the settle time is up is
              therefore busy, and waited on like any busy holder
  nixos-llm   one holder: the nixos-llm router and every provider behind
              it. GET /router/status lists its models with their
              provider's unit; the holder is the GPU memory of those
              units (the router's own unit holds none). Busy only while
              nothing in it can be freed, i.e. no loaded model is idle:
              an idle model beside a busy one is still given up. Freed
              with POST /router/free {mib: what is still missing}: the
              router frees its idle models in its own order (its model
              priorities, then least recently used) and never a busy
              one. A free that gets nothing (a load under way holds the
              router's room) is asked again, like waiting on a busy holder
  custom      one holder. busyCommand decides busy: exit 0 idle, 1 busy,
              anything else (or no answer in 10 s) busy too; freed with
              freeCommand, exit 0 = asked. Both run through /bin/sh as
              whoever runs gpu-broker, with GPU_BROKER_SERVICE,
              GPU_BROKER_URL (when set) and GPU_BROKER_MIB (the holder's
              current memory) in the environment

a service whose unit holds GPU memory but whose state cannot be read
(down, hung, garbled) is one busy holder: never freed, waited on.

requester: --for <service> or --for <service>:<model>. The requester's
own holders are never freed — except the other models of a llama-cpp or
ollama requester, which are candidates like anything else.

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
CMD_TIMEOUT = 10
MIB = 1024 * 1024

# kinds with one holder per model; a requester of these may free its other models
PER_MODEL = ("llama-cpp", "ollama")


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


def http(method, url, body=None, timeout=HTTP_TIMEOUT):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        return e.code, None


def run_command(h, cmd):
    """A custom service's command: its exit code, or None when it did not finish."""
    env = dict(os.environ, GPU_BROKER_SERVICE=h.service, GPU_BROKER_MIB=str(h.mib))
    if h.svc.get("url"):
        env["GPU_BROKER_URL"] = h.svc["url"]
    try:
        r = subprocess.run(["/bin/sh", "-c", cmd], env=env, capture_output=True, text=True, timeout=CMD_TIMEOUT)
    except subprocess.TimeoutExpired:
        log(f"{h.service}: '{cmd}' did not finish in {CMD_TIMEOUT} s")
        return None
    if r.returncode not in (0, 1) and r.stderr.strip():
        log(f"{h.service}: {r.stderr.strip().splitlines()[-1]}")
    return r.returncode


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
        self.target = None  # what it should be down to after a partial free


    @property
    def name(self):
        return f"{self.service}:{self.model}" if self.model else self.service

    def free(self, cfg, missing):
        """Ask the holder to let go; missing is the MiB still wanted."""
        kind, url = self.svc["kind"], (self.svc.get("url") or "").rstrip("/")
        if kind == "nixos-llm":
            # the router waits for each freed model to leave the GPU before
            # answering, so this may take a while
            status, doc = http("POST", f"{url}/router/free", {"mib": max(1, int(missing))}, timeout=cfg["timeoutSeconds"])
            freed = (doc or {}).get("freedMiB", 0) if status == 200 and isinstance(doc, dict) else 0
            self.target = max(0, self.mib - freed)
            return freed > 0
        if kind == "custom":
            return run_command(self, self.svc["freeCommand"]) == 0
        if kind == "breeze-tts":
            status, _ = http("POST", f"{url}/v1/unload", {})
        elif kind == "comfyui":
            status, _ = http("POST", f"{url}/free", {"unload_models": True, "free_memory": True})
        elif kind == "llama-cpp":
            status, _ = http("POST", f"{url}/models/unload", {"model": self.model})
        elif kind == "ollama":
            status, _ = http("POST", f"{url}/api/generate", {"model": self.model, "keep_alive": 0})
        else:
            return False
        return status == 200

    def remaining(self, cfg):
        """What the holder still has: its processes, or what Ollama reports for an unmatched model."""
        if self.pids:
            procs = gpu_processes(cfg)
            return sum(procs.get(p, 0) for p in self.pids)
        if self.svc["kind"] == "ollama":
            try:
                _, ps = http("GET", f"{self.svc['url'].rstrip('/')}/api/ps")
                return sum(m.get("size_vram", 0) for m in (ps or {}).get("models", []) if m.get("name") == self.model) // MIB
            except (OSError, ValueError):
                return self.mib
        return 0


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
            if svc["kind"] == "ollama":
                holders += ollama_holders(name, svc, pids, procs)
                continue
            if svc["kind"] == "nixos-llm":
                h = nixos_llm_holder(name, svc, by_unit, procs, cfg)
                claimed.update(h.pids)
                if h.pids:
                    holders.append(h)
                continue
            h = Holder(name, svc, pids=pids)
            h.mib = sum(procs[p] for p in pids)
            if not pids:
                continue
            url = (svc.get("url") or "").rstrip("/")
            # an answer that cannot be read counts as busy: never free what might be working
            if svc["kind"] == "custom":
                h.busy = run_command(h, svc["busyCommand"]) != 0
            elif svc["kind"] == "breeze-tts":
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
            # cannot be asked, and is not guessed at: whatever it holds counts as busy
            if svc["kind"] == "nixos-llm":
                # its memory is in its providers' units, which only it can name
                log(f"{name}: state unreadable ({e}), its providers' memory counts as unmanaged")
            if pids:
                log(f"{name}: state unreadable ({e}), counted as busy")
                h = Holder(name, svc, pids=pids)
                h.mib = sum(procs[p] for p in pids)
                h.busy = True
                holders.append(h)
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


def nixos_llm_holder(name, svc, by_unit, procs, cfg):
    url = svc["url"].rstrip("/")
    code, st = http("GET", f"{url}/router/status")
    if code != 200 or not isinstance(st, dict):
        raise ValueError(f"GET /router/status answered {code}")
    models = st.get("models") or []
    units = sorted({m["unit"] for m in models if m.get("unit")})
    others = {s["unit"]: n for n, s in cfg["services"].items() if n != name}
    for u in units:
        if u in others:
            log(f"{name}: {u} is also service {others[u]}'s unit; list the router in place of its providers")
    h = Holder(name, svc, pids=[p for u in units for p in by_unit.get(u, [])])
    h.mib = sum(procs[p] for p in h.pids)
    h.state = "loaded" if any(m.get("state") in ("loaded", "loading") for m in models) else "unloaded"
    freeable = [m for m in models if m.get("state") == "loaded" and not m.get("busy")]
    h.busy = not freeable
    used = [m["lastUsed"] for m in freeable if m.get("lastUsed")]
    if used:
        h.idle_seconds = int(time.time() - max(used))
    return h


def ollama_holders(name, svc, pids, procs):
    url = svc["url"].rstrip("/")
    code, ps = http("GET", f"{url}/api/ps")
    if code != 200 or not isinstance(ps, dict):
        raise ValueError(f"GET /api/ps answered {code}")
    by_blob = {}
    for p in pids:
        by_blob.setdefault(flag_value(cmdline_of(p), "--model"), []).append(p)
    out = []
    for m in ps.get("models", []):
        h = Holder(name, svc, model=m["name"])
        h.state = "loaded"
        # its runner, by blob; two runners of one blob cannot be told apart
        code, show = http("POST", f"{url}/api/show", {"model": m["name"]})
        blob = None
        if code == 200 and isinstance(show, dict):
            for line in (show.get("modelfile") or "").splitlines():
                if line.startswith("FROM "):
                    blob = line[5:].strip()
                    break
        runners = by_blob.get(blob, []) if blob else []
        if len(runners) == 1:
            h.pids = set(runners)
            h.mib = procs[runners[0]]
        else:
            h.mib = int(m.get("size_vram", 0)) // MIB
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
    if h.svc["kind"] in PER_MODEL and req_model is not None:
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
        now = h.remaining(cfg)
        if settled(h, now):
            return now
        time.sleep(0.5)
    return h.remaining(cfg)


def settled(h, now):
    if h.target is not None:  # a partial free: down to what was left in it
        return now <= max(h.target, floor_of(h))
    return now <= max(h.mib // 2, floor_of(h))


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
    deferred = set()  # asked, and will let go once its work is done: busy until then

    while True:
        mem = gpu_memory(cfg)
        if want is not None and mem["free"] >= want:
            log(f"{mem['free']} MiB free, {want} MiB wanted for {args.for_}: ok")
            return 0
        # a per-model requester's server is still asked, for its other models
        holders, _ = survey(cfg, skip=None if svc["kind"] in PER_MODEL else req_service)
        cands = [h for h in holders if not is_requester(h, req_service, req_model) and h.state != "unloaded"]
        for h in cands:
            h.busy = h.busy or h.name in deferred
        idle = [h for h in order(cands) if not h.busy and h.name not in tried and h.mib > floor_of(h)]
        busy = [h for h in cands if h.busy]

        for h in idle:
            free_now = gpu_memory(cfg)["free"]
            if want is not None and free_now >= want:
                break
            tried.add(h.name)
            freed = h.free(cfg, h.mib if want is None else want - free_now)
            if h.svc["kind"] == "nixos-llm":
                # one holder for many models: whatever is left in it (busy
                # models, or a load holding its room) is looked at again
                # next round, and waited on like any busy holder
                tried.discard(h.name)
                busy.append(h)
            if freed:
                left = settle(cfg, h)
                if h.svc["kind"] == "ollama" and not settled(h, left):
                    deferred.add(h.name)
                    busy.append(h)
                    log(f"{h.name} still in use: it lets go once its requests are done")
                else:
                    log(f"freed {h.name} (priority {h.svc['priority']}): {h.mib} -> {left} MiB")
            elif h.svc["kind"] == "nixos-llm":
                log(f"{h.name} freed nothing yet (a load holds its room, or its model turned busy), asked again")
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
