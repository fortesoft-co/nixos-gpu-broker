#!/usr/bin/env python3
"""Hermetic make-room/status cycle: no GPU, no network, no root, no nix.

A fake nvidia-smi and a fake /proc describe the processes holding the
GPU; fake breeze-tts, comfyui, llama-cpp (router + one instance per
model) and ollama servers, and a custom service driven by commands,
answer the broker, and freeing through them shrinks the fake memory. Every scenario resets that world and checks what the broker
freed, in what order, and its exit code.
"""

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
BROKER = os.path.join(HERE, "..", "tools", "gpu_broker.py")
TOTAL = 24000

tmp = tempfile.mkdtemp(prefix="gpu-broker-test-")
STATE = os.path.join(tmp, "state.json")
PROC = os.path.join(tmp, "proc")
lock = threading.Lock()
world = {}
violations = []


def save():
    with open(STATE, "w") as f:
        json.dump({"total": TOTAL, "procs": {str(p): m for p, m in world["procs"].items()}}, f)


def set_proc(pid, unit, mib, cmdline=()):
    world["procs"][pid] = mib
    d = os.path.join(PROC, str(pid))
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "cgroup"), "w") as f:
        f.write(f"0::/system.slice/{unit}\n")
    with open(os.path.join(d, "cmdline"), "wb") as f:
        f.write(b"\0".join(a.encode() for a in cmdline) + b"\0")


# fake nvidia-smi: reads the state file
smi = os.path.join(tmp, "nvidia-smi")
with open(smi, "w") as f:
    f.write(f"""#!{sys.executable}
import json, sys
s = json.load(open({STATE!r}))
used = sum(s["procs"].values())
if any(a.startswith("--query-gpu") for a in sys.argv):
    print(f"{{s['total']}}, {{used}}, {{s['total'] - used}}")
else:
    for p, m in s["procs"].items():
        print(f"{{p}}, {{m}}")
""")
os.chmod(smi, 0o755)


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, body=None):
        raw = json.dumps(body).encode() if body is not None else b""
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        with lock:
            self.server.get(self)

    def do_POST(self):
        with lock:
            self.server.post(self, self.body())


def serve(get, post):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.get, srv.post = get, post
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv.server_address[1]


# breeze-tts: pid 100
def breeze_get(h):
    b = world["breeze"]
    if b.get("hang"):  # what a pre-load hook's own server does: its status waits on the load
        violations.append("asked the requester for its own status")
        return h.reply(503)
    h.reply(200, {"status": "ok", "loaded": b["loaded"], "busy": b["busy"], "idle_seconds": b["idle"]})


def breeze_post(h, body):
    b = world["breeze"]
    if h.path != "/v1/unload":
        return h.reply(404)
    if b["busy"]:
        return h.reply(409, {"error": "busy"})
    world["freed"].append("breeze-tts")
    b["loaded"] = False
    world["procs"][100] = 20
    save()
    h.reply(200, {"loaded": False})


# comfyui: pid 200
def comfy_get(h):
    c = world["comfy"]
    if c.get("broken"):
        return h.reply(500)
    h.reply(200, {"queue_running": [["job"]] if c["busy"] else [], "queue_pending": []})


def comfy_post(h, body):
    if h.path != "/free" or not body.get("unload_models"):
        return h.reply(400)
    if not world["comfy"]["busy"]:  # comfyui applies it between jobs
        world["freed"].append("comfyui")
        world["procs"][200] = min(world["procs"][200], 400)  # its cuda context stays
        save()
    h.reply(200)


# llama-cpp: router (no gpu) + instances pid 300+i on their own ports
def router_get(h):
    if h.path.startswith("/slots") or "model=" in h.path:
        violations.append(f"router asked {h.path}: that would load a model")
        return h.reply(400)
    data = []
    for mid, m in world["llama"].items():
        args = ["llama-server", "--port", str(m["port"]), "--alias", mid] if m["state"] != "unloaded" else ["llama-server", "--port", "0"]
        data.append({"id": mid, "status": {"value": m["state"], "args": args}})
    h.reply(200, {"data": data})


def router_post(h, body):
    m = world["llama"].get(body.get("model"))
    if h.path != "/models/unload" or m is None:
        return h.reply(400)
    if m["busy"]:
        violations.append(f"unloaded busy model {body['model']}")
    world["freed"].append(f"llm:{body['model']}")
    m["state"] = "unloaded"
    world["procs"].pop(m["pid"], None)
    save()
    h.reply(200, {"success": True})


def instance(mid):
    def get(h):
        if h.path != "/slots":
            return h.reply(404)
        h.reply(200, [{"id": 0, "is_processing": world["llama"][mid]["busy"]}])

    return get


# ollama: one runner per loaded model, pid 400+i, found by its blob
def ollama_unload(name):
    m = world["ollama"][name]
    world["freed"].append(f"ollama:{name}")
    m["loaded"] = False
    world["procs"].pop(m["pid"], None)
    save()


def ollama_finish(name):
    """The model's request ends; an unload asked meanwhile happens now, as in Ollama."""
    with lock:
        m = world["ollama"][name]
        m["busy"] = False
        if m.get("pending"):
            ollama_unload(name)


def ollama_get(h):
    if world.get("ollama_broken"):
        return h.reply(500)
    if h.path != "/api/ps":
        return h.reply(404)
    h.reply(200, {"models": [
        {"name": n, "model": n, "size_vram": world["procs"][m["pid"]] * 1024 * 1024 - 300 * 1024 * 1024}
        for n, m in world["ollama"].items() if m["loaded"]
    ]})


def ollama_post(h, body):
    m = world["ollama"].get(body.get("model"))
    if m is None:
        return h.reply(404, {"error": "model not found"})
    if h.path == "/api/show":
        return h.reply(200, {"modelfile": f"# Modelfile\nFROM /blobs/{m['blob']}\nTEMPLATE x\n"})
    if h.path == "/api/generate" and body.get("keep_alive") == 0 and "prompt" not in body:
        if m["busy"]:
            m["pending"] = True  # ollama waits for the model's requests
        else:
            ollama_unload(body["model"])
        return h.reply(200, {"done": True, "done_reason": "unload"})
    violations.append(f"ollama asked {h.path} {body}")
    h.reply(400)


# nixos-llm router: models on two provider units, pid 600+i; frees idle
# models in its own order (the order they are listed) until mib are gone
def nx_get(h):
    if world.get("nx_broken"):
        return h.reply(500)
    if h.path != "/router/status":
        violations.append(f"nixos-llm router asked GET {h.path}")
        return h.reply(404)
    rows = [{"name": n, "provider": m["unit"].split(".")[0], "unit": m["unit"],
             "state": "loaded" if m["pid"] in world["procs"] else "unloaded",
             "busy": m["busy"], "heldMiB": world["procs"].get(m["pid"], 0), "priority": 0, "lastUsed": None}
            for n, m in world["nx"].items()]
    h.reply(200, {"busy": any(r["busy"] for r in rows), "heldMiB": sum(r["heldMiB"] for r in rows), "models": rows})


def nx_post(h, body):
    if h.path != "/router/free" or not isinstance(body.get("mib"), int):
        return h.reply(400)
    world["nx_asked"].append(body["mib"])
    if world["nx_hold"] > 0:  # a load holds the room: nothing this time
        world["nx_hold"] -= 1
        return h.reply(200, {"freedMiB": 0, "remainingMiB": body["mib"]})
    freed = 0
    for n, m in world["nx"].items():
        if freed >= body["mib"]:
            break
        if m["busy"] or m["pid"] not in world["procs"]:
            continue
        freed += world["procs"].pop(m["pid"])
        world["freed"].append(f"nx:{n}")
    save()
    h.reply(200, {"freedMiB": freed, "remainingMiB": max(0, body["mib"] - freed)})


# custom: pid 500, driven by the commands below, which report back here
def custom_get(h):
    h.reply(404)


def custom_post(h, body):
    c = world["custom"]
    c["calls"].append(body)
    if h.path == "/busy":
        return h.reply(200, {"exit": c["exit"]})
    if h.path == "/free":
        if c["exit"] != 0:
            violations.append("freed a custom service that was not idle")
        world["freed"].append("custom")
        world["procs"][500] = 0
        save()
        return h.reply(200, {"exit": 0})
    h.reply(404)


helper = os.path.join(tmp, "custom-helper")
with open(helper, "w") as f:
    f.write(f"""#!{sys.executable}
import json, os, sys, urllib.request
env = {{k: v for k, v in os.environ.items() if k.startswith("GPU_BROKER_")}}
req = urllib.request.Request(os.environ["GPU_BROKER_URL"] + "/" + sys.argv[1], data=json.dumps(env).encode(), method="POST")
sys.exit(json.load(urllib.request.urlopen(req))["exit"])
""")
os.chmod(helper, 0o755)

BREEZE = serve(breeze_get, breeze_post)
COMFY = serve(comfy_get, comfy_post)
ROUTER = serve(router_get, router_post)
PORTS = {mid: serve(instance(mid), lambda h, b: h.reply(404)) for mid in ("big", "small")}
OLLAMA = serve(ollama_get, ollama_post)
NX = serve(nx_get, nx_post)
CUSTOM = serve(custom_get, custom_post)

CONFIG = os.path.join(tmp, "config.json")
with open(CONFIG, "w") as f:
    json.dump({
        "gpu": 0, "marginMiB": 500, "timeoutSeconds": 3, "settleSeconds": 2,
        "lockFile": os.path.join(tmp, "lock"),
        "services": {
            "llm": {"kind": "llama-cpp", "unit": "llama-cpp.service", "url": f"http://127.0.0.1:{ROUTER}", "priority": 300, "needMiB": None},
            "breeze-tts": {"kind": "breeze-tts", "unit": "breeze-tts.service", "url": f"http://127.0.0.1:{BREEZE}", "priority": 200, "needMiB": 3000},
            "comfyui": {"kind": "comfyui", "unit": "comfyui.service", "url": f"http://127.0.0.1:{COMFY}", "priority": 100, "needMiB": None, "floorMiB": 400},
            "ollama": {"kind": "ollama", "unit": "ollama.service", "url": f"http://127.0.0.1:{OLLAMA}", "priority": 250, "needMiB": None},
            "router": {"kind": "nixos-llm", "unit": "llm-router.service", "url": f"http://127.0.0.1:{NX}", "priority": 280, "needMiB": None},
            "custom": {"kind": "custom", "unit": "custom.service", "url": f"http://127.0.0.1:{CUSTOM}", "priority": 50, "needMiB": None,
                       "busyCommand": f"{helper} busy", "freeCommand": f"{helper} free"},
        },
    }, f)


def reset(breeze=2900, breeze_busy=False, breeze_loaded=True, comfy=8000, comfy_busy=False,
          big=None, big_busy=False, small=None, small_state="loaded", desktop=600,
          oa=None, oa_busy=False, ob=None, custom=None, custom_exit=0, nx=None):
    """Fresh world. big/small are llama models', oa/ob ollama models' and
    custom the custom service's MiB; None = not loaded."""
    world.clear()
    world.update(procs={}, freed=[], breeze={"loaded": breeze_loaded, "busy": breeze_busy, "idle": 60},
                 comfy={"busy": comfy_busy}, llama={}, ollama={}, custom={"exit": custom_exit, "calls": []},
                 nx={}, nx_asked=[], nx_hold=0)
    # nx: {model: (mib, busy)}, the first on one provider unit, the rest on another
    for i, (n, (mib, busy)) in enumerate((nx or {}).items()):
        unit = "nx-one.service" if i == 0 else "nx-two.service"
        world["nx"][n] = {"unit": unit, "busy": busy, "pid": 600 + i}
        set_proc(600 + i, unit, mib)
    for i, (name, mib, busy) in enumerate((("a", oa, oa_busy), ("b", ob, False))):
        world["ollama"][name] = {"loaded": mib is not None, "busy": busy, "pid": 400 + i, "blob": f"sha256-{name}"}
        if mib is not None:
            set_proc(400 + i, "ollama.service", mib, ["llama-server", "--model", f"/blobs/sha256-{name}", "--port", str(41000 + i)])
    if custom is not None:
        set_proc(500, "custom.service", custom)
    set_proc(100, "breeze-tts.service", breeze)
    set_proc(200, "comfyui.service", comfy)
    set_proc(900, "app-desktop.scope", desktop)
    for i, (mid, mib, busy, state) in enumerate((("big", big, big_busy, "loaded"), ("small", small, False, small_state))):
        if mib is None:
            world["llama"][mid] = {"state": "unloaded", "busy": False, "port": 0, "pid": None}
            continue
        pid = 300 + i
        world["llama"][mid] = {"state": state, "busy": busy, "port": PORTS[mid], "pid": pid}
        set_proc(pid, "llama-cpp.service", mib, ["llama-server", "--port", str(PORTS[mid]), "--alias", mid])
    save()


def broker(*args):
    env = dict(os.environ, GPU_BROKER_NVIDIA_SMI=smi, GPU_BROKER_PROC=PROC, GPU_BROKER_CONFIG=CONFIG)
    r = subprocess.run([sys.executable, BROKER, *args], env=env, capture_output=True, text=True, timeout=60)
    return r.returncode, r.stdout, r.stderr


failures = 0


def check(name, cond, detail=""):
    global failures
    print(f"{'ok  ' if cond else 'FAIL'} {name}{'' if cond else ' — ' + detail}")
    failures += 0 if cond else 1


def scenario(name, expect_rc, expect_freed, *args, **world_kw):
    reset(**world_kw)
    rc, out, err = broker(*args)
    check(f"{name}: exit {expect_rc}", rc == expect_rc, f"got {rc}\n{err}")
    check(f"{name}: freed {expect_freed}", world["freed"] == expect_freed, f"got {world['freed']}\n{err}")
    return rc, out, err


# used = 2900 + 8000 + 600 = 11500, free 12500
scenario("already enough room", 0, [], "make-room", "--for", "llm:big", "--need", "10000")
scenario("lowest priority goes first, and only as much as needed", 0, ["comfyui"],
         "make-room", "--for", "llm:big", "--need", "16000")
scenario("then the next priority", 0, ["comfyui", "breeze-tts"],
         "make-room", "--for", "llm:big", "--need", "20000")
scenario("a busy holder is skipped, never interrupted, then waited on", 3, ["comfyui"],
         "make-room", "--for", "llm:big", "--need", "21000", breeze_busy=True, comfy=8000)
scenario("requester's own model is untouched, its other models are candidates", 0, ["comfyui", "breeze-tts", "llm:small"],
         "make-room", "--for", "llm:big", "--need", "15000", big=6000, small=5000)
scenario("any requester may free idle holders of a higher priority", 2, ["comfyui", "llm:big"],
         "make-room", "--for", "breeze-tts", "--need", "21000", big=3000)
scenario("needMiB is the default request", 0, [], "make-room", "--for", "breeze-tts")
scenario("sleeping models are idle and freed", 0, ["breeze-tts", "llm:small"],
         "make-room", "--for", "comfyui", "--need", "21500", comfy=1000, small=450, small_state="sleeping")
scenario("busy model is skipped while lower ones go", 3, ["breeze-tts"],
         "make-room", "--for", "comfyui", "--need", "20000", comfy=1000, big=9000, big_busy=True)
scenario("--all frees every idle holder but the requester", 0, ["comfyui", "breeze-tts", "llm:small"],
         "make-room", "--for", "llm:big", "--all", big=6000, small=2000)
scenario("only busy holders left: waits, then times out", 3, [],
         "make-room", "--for", "llm:big", "--need", "20000", breeze_busy=True, comfy_busy=True)
rc, out, err = scenario("nothing at all to free", 2, [],
         "make-room", "--for", "llm:big", "--need", "23500", breeze=17, breeze_loaded=False, comfy=0)
check("the unmanaged process is never touched", 900 in world["procs"] and world["procs"][900] == 600)

# a busy holder that finishes while make-room waits gets freed then
reset(breeze_busy=True, comfy=200)
timer = threading.Timer(1.5, lambda: world["breeze"].update(busy=False))
timer.start()
rc, out, err = broker("make-room", "--for", "llm:big", "--need", "22000")
timer.join()
check("waits for a busy holder, frees it once idle: exit 0", rc == 0, f"got {rc}\n{err}")
check("waits for a busy holder, frees it once idle: freed it", "breeze-tts" in world["freed"], str(world["freed"]))

reset(big=6000)
rc, out, err = broker("status", "--json")
st = json.loads(out)
names = {h["name"]: h for h in st["holders"]}
check("status lists every holder", set(names) == {"llm:big", "breeze-tts", "comfyui"}, str(names))
check("status lists unmanaged processes", [u["pid"] for u in st["unmanaged"]] == [900], str(st["unmanaged"]))
check("status changes nothing", world["freed"] == [], str(world["freed"]))
rc, out, err = broker("make-room", "--for", "nope", "--need", "1")
check("unknown requester is a usage error", rc != 0 and "unknown service" in err, err)
rc, out, err = broker("make-room", "--for", "comfyui")
check("no need and no needMiB is a usage error", rc != 0 and "--need" in err, err)

scenario("a holder at its floor is not asked", 0, ["breeze-tts"],
         "make-room", "--for", "llm:big", "--need", "21000", comfy=400)
reset(comfy=8000)
import time as _t
_t0 = _t.monotonic()
broker("make-room", "--for", "llm:big", "--need", "16000")
check("a free down to the floor settles at once", _t.monotonic() - _t0 < 1.5, f"{_t.monotonic() - _t0:.1f} s")

reset(comfy=8000)
world["breeze"]["hang"] = True
rc, out, err = broker("make-room", "--for", "breeze-tts")
check("a requester is not asked for its own status (pre-load hooks)", rc == 0 and world["freed"] == [], f"{rc} {world['freed']}\n{err}")
world["breeze"]["hang"] = False

reset(comfy=8000)
world["comfy"]["broken"] = True
rc, out, err = broker("make-room", "--for", "llm:big", "--need", "16000", "--timeout", "1")
check("a service whose busy state cannot be read is never freed", "comfyui" not in world["freed"], str(world["freed"]))

# ── ollama ──
# used = 2900 + 8000 + 600 = 11500 without them
scenario("ollama models are freed one at a time, lowest priority first", 0, ["comfyui", "breeze-tts", "ollama:a"],
         "make-room", "--for", "llm:big", "--need", "15000", oa=6000, ob=5000)
scenario("an ollama requester frees its other models, never its own", 0, ["comfyui", "breeze-tts", "ollama:b"],
         "make-room", "--for", "ollama:a", "--need", "13000", oa=6000, ob=5000)
reset(big=6000, oa=6000)
rc, out, err = broker("status", "--json")
names = {h["name"]: h for h in json.loads(out)["holders"]}
check("status shows an ollama model with its runner's memory", names.get("ollama:a", {}).get("mib") == 6000, str(names))

reset(comfy=400, breeze=17, breeze_loaded=False, oa=20000, oa_busy=True)
timer = threading.Timer(3.0, lambda: ollama_finish("a"))
timer.start()
rc, out, err = broker("make-room", "--for", "llm:big", "--need", "20000", "--timeout", "15")
timer.join()
check("a busy ollama model lets go once its request ends: exit 0", rc == 0, f"got {rc}\n{err}")
check("a busy ollama model lets go once its request ends: freed after, not during", world["freed"] == ["ollama:a"], f"{world['freed']}\n{err}")
check("a busy ollama model is reported as waited on", "still in use" in err, err)

scenario("an ollama model busy past the timeout: exit 3, nothing interrupted", 3, [],
         "make-room", "--for", "llm:big", "--need", "20000", comfy=400, breeze=17, breeze_loaded=False, oa=20000, oa_busy=True)

reset(comfy=400, breeze=17, breeze_loaded=False, oa=20000)
world["ollama_broken"] = True
rc, out, err = broker("make-room", "--for", "llm:big", "--need", "20000", "--timeout", "1")
check("ollama whose state cannot be read counts as busy: waited on (exit 3), not given up on (2)", rc == 3, f"got {rc}\n{err}")
check("ollama whose state cannot be read is never freed", world["freed"] == [], str(world["freed"]))

# ── custom ──
scenario("an idle custom service is freed, lowest priority first", 0, ["custom"],
         "make-room", "--for", "llm:big", "--need", "11000", custom=3000)
calls = world["custom"]["calls"]
check("custom commands get the service, its url and its memory",
      bool(calls) and calls[-1].get("GPU_BROKER_SERVICE") == "custom" and calls[-1].get("GPU_BROKER_MIB") == "3000"
      and calls[-1].get("GPU_BROKER_URL", "").endswith(str(CUSTOM)), str(calls))
scenario("a busy custom service (exit 1) is not freed", 0, ["comfyui"],
         "make-room", "--for", "llm:big", "--need", "11000", custom=3000, custom_exit=1)
scenario("a custom busy check that fails (exit 7) counts as busy", 0, ["comfyui"],
         "make-room", "--for", "llm:big", "--need", "11000", custom=3000, custom_exit=7)

# ── nixos-llm ──
# used = 2900 + 8000 + 600 + its models; total 24000
scenario("nixos-llm frees only what is missing, in the router's order", 0, ["comfyui", "nx:a"],
         "make-room", "--for", "breeze-tts", "--need", "9000", nx={"a": (6000, False), "b": (5000, False)})
check("nixos-llm is asked for the shortfall", world["nx_asked"] == [400], str(world["nx_asked"]))
scenario("nixos-llm: an idle model beside a busy one is freed, the busy one never", 3, ["comfyui", "nx:b"],
         "make-room", "--for", "breeze-tts", "--need", "15000", nx={"a": (6000, True), "b": (5000, False)})
scenario("nixos-llm: only busy models: waited on", 3, ["comfyui"],
         "make-room", "--for", "breeze-tts", "--need", "15000", nx={"a": (6000, True)})
scenario("nixos-llm in --all: every idle model goes, done at once", 0, ["comfyui", "nx:a", "nx:b"],
         "make-room", "--for", "breeze-tts", "--all", nx={"a": (6000, False), "b": (5000, False)})
scenario("nixos-llm as requester: everything else goes, its models stay", 0, ["comfyui", "breeze-tts"],
         "make-room", "--for", "router", "--all", nx={"a": (6000, False)})
reset(nx={"a": (6000, False), "b": (5000, False)})
world["nx_hold"] = 1
rc, out, err = broker("make-room", "--for", "breeze-tts", "--need", "9000", "--timeout", "10")
check("nixos-llm freeing nothing (a load holds the room) is asked again", rc == 0 and world["freed"] == ["comfyui", "nx:a"] and len(world["nx_asked"]) == 2,
      f"{rc} {world['freed']} {world['nx_asked']}\n{err}")
reset(nx={"a": (6000, False), "b": (5000, False)})
rc, out, err = broker("status", "--json")
st = json.loads(out)
names = {h["name"]: h for h in st["holders"]}
check("status: nixos-llm is one holder with its providers' memory", names.get("router", {}).get("mib") == 11000 and not names["router"]["busy"], str(names))
check("status: the providers' processes are not unmanaged", [u["pid"] for u in st["unmanaged"]] == [900], str(st["unmanaged"]))
reset(nx={"a": (6000, False)})
world["nx_broken"] = True
rc, out, err = broker("make-room", "--for", "breeze-tts", "--need", "9000", "--timeout", "1")
check("nixos-llm whose status cannot be read is never freed", not any(f.startswith("nx:") for f in world["freed"]) and "unreadable" in err, f"{world['freed']}\n{err}")

check("the router was never asked anything that loads a model, and no busy model was unloaded",
      not violations, "; ".join(violations))

if failures:
    print(f"\n{failures} FAILED")
    sys.exit(1)
print("\nFUNCTIONAL TEST PASSED")
