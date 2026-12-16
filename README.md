# nixos-gpu-broker

Make room on a shared GPU. Several services keep models resident in GPU
memory long after they last used them. Right before one of them needs
memory, `gpu-broker make-room` works out who is holding the GPU and asks
the **idle** holders to let go — lowest priority first — until enough is
free. A **busy** service is never interrupted: when only busy holders are
left, the broker waits for them, up to a timeout.

There is no daemon. Every run reads the GPU (`nvidia-smi`) and the
services' own APIs afresh; a lock file keeps two runs from freeing the
same memory twice.

## Supported services

| kind | busy when | freed with |
| --- | --- | --- |
| `llama-cpp` (router mode) | a model is loading, or a slot of a loaded model is processing — asked of the model's instance directly, never through the router, which would load it | `POST /models/unload`, one model at a time |
| `comfyui` | `GET /queue` has running or pending work | `POST /free` (applied between jobs) |
| `breeze-tts` | `GET /health` says `busy` | `POST /v1/unload` (refuses with 409 while busy) |
| `ollama` | not reported by Ollama — see below | `keep_alive: 0` to `POST /api/generate`, one model at a time |
| `nixos-llm` (its router) | no loaded model is idle (`GET /router/status`) | `POST /router/free` with the MiB still missing |
| `custom` | your `busyCommand` exits non-zero | your `freeCommand` |

A GPU process belongs to a service by its systemd unit (from
`/proc/<pid>/cgroup`). Processes outside every configured unit — the
desktop, browsers — are reported by `status` and never touched. A
service whose state cannot be read while it holds memory counts as busy.

**Ollama** does not say whether a model is processing, so the broker
asks every loaded model to unload. That is safe because Ollama holds an
unload back until the model's requests are done: a model still holding
its memory once `settleSeconds` is up is treated as busy and waited on.
The catch is that it unloads once its requests end even if the room is
no longer needed by then. Ollama has no pre-load hook, so it gives room
rather than asking for it.

**nixos-llm** is the [nixos-llm](https://github.com/fortesoft-co/nixos-llm)
router with every provider behind it, as one holder: list it *in place
of* entries for its providers. Its memory is that of its providers'
units, which the router names in `/router/status` (`unit` is the
router's own, which holds none). It counts as busy only while none of
its loaded models is idle, so an idle model beside a busy one can still
go. A free asks for what is still missing; the router picks which
models go, by its own model priorities and then least recently used,
and never a busy one.

```nix
services.llm = { kind = "nixos-llm"; url = "http://127.0.0.1:8081"; priority = 280; };
```

**Custom** entries cover anything else:

```nix
services.my-service = {
  kind = "custom";
  priority = 150;
  busyCommand = "${pkgs.curl}/bin/curl -fs http://127.0.0.1:9000/idle";  # exit 0 idle, 1 busy
  freeCommand = "${pkgs.curl}/bin/curl -fsX POST http://127.0.0.1:9000/unload";
};
```

`busyCommand`: exit 0 idle, 1 busy; anything else, or no answer within
10 s, counts as busy. `freeCommand`: exit 0 means asked; whether memory
actually went is read from the GPU. Both run through `/bin/sh` with
`GPU_BROKER_SERVICE`, `GPU_BROKER_URL` (when `url` is set) and
`GPU_BROKER_MIB` in the environment — and as **whoever runs
gpu-broker**: a service's pre-load hook, a user's script. Use absolute
paths, and only commands every caller may run (`systemctl stop` works
for root callers only).

## Usage

```nix
{
  inputs.nixos-gpu-broker.url = "github:fortesoft-co/nixos-gpu-broker";
}
```

```nix
{ nixos-gpu-broker, ... }:
{
  imports = [ nixos-gpu-broker.nixosModules.gpu-broker ];

  cfg.gpu-broker = {
    enable = true;
    services = {
      llama-cpp = { kind = "llama-cpp"; url = "http://127.0.0.1:8080"; priority = 300; };
      breeze-tts = { kind = "breeze-tts"; url = "http://127.0.0.1:1923"; priority = 200; needMiB = 3072; };
      comfyui = { kind = "comfyui"; url = "http://127.0.0.1:8188"; priority = 100; };
      ollama = { kind = "ollama"; url = "http://127.0.0.1:11434"; priority = 250; };
    };
  };
}
```

`priority`: higher keeps its memory longer. `unit` defaults to
`<name>.service`. `needMiB` is what a service asks for when it calls
`make-room` without `--need` (from a pre-load hook, say). `floorMiB` is
what a service keeps however idle it is — ComfyUI's CUDA context, for
one — so the broker does not ask it to free what it cannot.

```
gpu-broker status                                   # who holds what, busy or idle
gpu-broker make-room --for breeze-tts               # its needMiB
gpu-broker make-room --for llama-cpp:<model> --need 20000
gpu-broker make-room --for llama-cpp:<model> --all  # every idle holder but the requester
```

The requester's own holders are never freed, except the *other* models
of a `llama-cpp` or `ollama` requester, which are candidates like
anything else.

Exit codes: `0` room made (or already there), `1` usage or config error,
`2` not enough memory and nothing idle left to free, `3` timed out
waiting on busy holders.

`cfg.gpu-broker.command` is the CLI's absolute path, already pointed at
the system config — for hooks running with a minimal `PATH`:

```nix
services.breeze-tts.beforeLoad = "${config.cfg.gpu-broker.command} make-room --for breeze-tts";
```

## Options

| option | default | |
| --- | --- | --- |
| `gpu` | `0` | nvidia-smi index of the shared GPU |
| `marginMiB` | `512` | headroom on top of every request |
| `timeoutSeconds` | `120` | how long make-room waits on busy holders |
| `settleSeconds` | `15` | how long a free is given to show up before the next holder is asked |

## Testing

```
tests/functional.sh    hermetic make-room/status cycle (fake nvidia-smi, /proc and service APIs)
tests/eval.sh          option surface via nixosSystem; NIXPKGS=<flake ref> to pin nixpkgs
```

## License

AGPL-3.0-only — see [LICENSE](LICENSE).
