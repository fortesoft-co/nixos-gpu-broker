#!/usr/bin/env python3
"""Hermetic make-room/status cycle: no GPU, no network, no root, no nix.

A fake nvidia-smi and a fake /proc describe the processes holding the
GPU; fake breeze-tts, comfyui and llama-cpp (router + one instance per
model) servers answer the broker, and freeing through them shrinks the
fake memory. Every scenario resets that world and checks what the broker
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


BREEZE = serve(breeze_get, breeze_post)
COMFY = serve(comfy_get, comfy_post)
ROUTER = serve(router_get, router_post)
PORTS = {mid: serve(instance(mid), lambda h, b: h.reply(404)) for mid in ("big", "small")}

CONFIG = os.path.join(tmp, "config.json")
with open(CONFIG, "w") as f:
    json.dump({
        "gpu": 0, "marginMiB": 500, "timeoutSeconds": 3, "settleSeconds": 2,
        "lockFile": os.path.join(tmp, "lock"),
        "services": {
            "llm": {"kind": "llama-cpp", "unit": "llama-cpp.service", "url": f"http://127.0.0.1:{ROUTER}", "priority": 300, "needMiB": None},
            "breeze-tts": {"kind": "breeze-tts", "unit": "breeze-tts.service", "url": f"http://127.0.0.1:{BREEZE}", "priority": 200, "needMiB": 3000},
            "comfyui": {"kind": "comfyui", "unit": "comfyui.service", "url": f"http://127.0.0.1:{COMFY}", "priority": 100, "needMiB": None, "floorMiB": 400},
        },
    }, f)


def reset(breeze=2900, breeze_busy=False, breeze_loaded=True, comfy=8000, comfy_busy=False,
          big=None, big_busy=False, small=None, small_state="loaded", desktop=600):
    """Fresh world. big/small are llama models' MiB, None = not loaded."""
    world.clear()
    world.update(procs={}, freed=[], breeze={"loaded": breeze_loaded, "busy": breeze_busy, "idle": 60},
                 comfy={"busy": comfy_busy}, llama={})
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

check("the router was never asked anything that loads a model, and no busy model was unloaded",
      not violations, "; ".join(violations))

if failures:
    print(f"\n{failures} FAILED")
    sys.exit(1)
print("\nFUNCTIONAL TEST PASSED")
