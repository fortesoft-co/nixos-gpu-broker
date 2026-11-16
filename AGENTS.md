# AGENTS.md

Rules and instructions for agents and humans contributing to this
repository: a NixOS module and CLI that make room on a shared GPU by
asking idle services to free their memory, lowest priority first,
never interrupting a busy one.

## Content rules (hard — apply to every commit)

- **Content-free by policy.** No host values, model names, ports of a
  real deployment, users, secrets, or any consumer content lives here:
  which services share a GPU and how they rank belongs to the
  consumer's host config. This repo ships machinery only. Examples and
  tests use placeholders.
- The repo's history is part of the repo: every rule above applies to
  commit messages too.

## Scratchpad

`.scratch/` (gitignored) is the local scratchpad: throwaway configs
against live services, working notes. Local-only — never commit it,
never reference it from tracked files.

## Module map

```
flake.nix               nixosModules.gpu-broker (keyed: imported once)
modules/options.nix     cfg.gpu-broker.* — the whole option surface
modules/gpu-broker.nix  config file, the wrapped CLI (cfg.gpu-broker.command),
                        lock dir, assertions
tools/gpu_broker.py     the runtime; its module docstring is the full
                        contract (config shape, kinds, exit codes)
tests/                  functional.sh (hermetic cycle against fakes) and
                        eval.sh (option surface via nixosSystem)
```

## Golden rules

1. **Never interrupt a busy service.** Busy holders are waited on,
   never freed; when busy cannot be determined, the holder counts as
   busy. A new kind must have a reliable busy signal before it has a
   free action — or a free the service itself holds back until its
   work is done (ollama), so that asking a busy holder cannot cut
   anything short. A custom kind's busy signal is its user's command;
   a failing command counts as busy.
2. **Never cause a load while looking.** Inspecting a service must not
   change its state — e.g. llama-server's router loads any model a
   request names, so busy checks go to the model's instance directly.
3. **Stateless.** Every run reads the GPU and the services afresh; no
   daemon, no cache. The lock file is the only shared state.
4. **Only configured services are touched.** Anything else on the GPU
   is reported, never acted on.
5. **The flake only sees tracked files.** After creating any file the
   eval must see: `git add` it first.

## Testing

```
tests/functional.sh    hermetic (no GPU, network, root or nix)
tests/eval.sh          NIXPKGS=<flake ref> to pin the eval nixpkgs
```

Both must pass before any host integration work.
