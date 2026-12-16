#!/usr/bin/env sh
# Eval harness: renders placeholder services through a real nixosSystem
# eval and prints the generated config, the CLI path, tmpfiles rules and
# the assertions that must fail — the option surface in one shot.
# Override the nixpkgs with NIXPKGS (a flake ref; must be resolvable
# locally for offline runs).
set -eu

NIXPKGS="${NIXPKGS:-github:NixOS/nixpkgs/nixpkgs-unstable}"
here=$(cd "$(dirname "$0")" && pwd)

nix eval --impure --json --expr "
let
  np = builtins.getFlake \"$NIXPKGS\";
  lib = np.lib;
  mk = extra: lib.nixosSystem {
    system = \"x86_64-linux\";
    modules = [
      (import $here/../modules/gpu-broker.nix)
      {
        cfg.gpu-broker = {
          enable = true;
          services.router = { kind = \"llama-cpp\"; unit = \"example-router.service\"; url = \"http://127.0.0.1:9001\"; priority = 300; };
          services.speech = { kind = \"breeze-tts\"; url = \"http://127.0.0.1:9002\"; priority = 200; needMiB = 3000; };
          services.images = { kind = \"comfyui\"; url = \"http://127.0.0.1:9003\"; priority = 100; };
          services.chat = { kind = \"ollama\"; url = \"http://127.0.0.1:9004\"; priority = 250; };
          services.llm = { kind = \"nixos-llm\"; url = \"http://127.0.0.1:9005\"; priority = 280; };
          services.other = { kind = \"custom\"; priority = 50; busyCommand = \"/bin/true\"; freeCommand = \"/bin/true\"; };
        };
      }
      extra
    ];
  };
  good = mk { };
  # only ours: a minimal eval trips base-system assertions (no fileSystems, no boot loader)
  failing = sys: builtins.filter (lib.hasPrefix \"cfg.gpu-broker\") (map (a: a.message) (builtins.filter (a: !a.assertion) sys.config.assertions));
  dupUnit = mk { cfg.gpu-broker.services.images.unit = lib.mkForce \"speech.service\"; };
  badUrl = mk { cfg.gpu-broker.services.images.url = lib.mkForce \"127.0.0.1:9003\"; };
  noUrl = mk { cfg.gpu-broker.services.chat.url = lib.mkForce null; };
  customNoCmd = mk { cfg.gpu-broker.services.other.freeCommand = lib.mkForce null; };
  cmdOnHttp = mk { cfg.gpu-broker.services.images.busyCommand = \"/bin/true\"; };
  config = builtins.fromJSON (builtins.readFile good.config.environment.etc.\"gpu-broker/config.json\".source);
  ok = c: msg: if c then true else throw \"EVAL CHECK FAILED: \${msg}\";
in {
  checks = [
    (ok (config.services.speech.unit == \"speech.service\") \"unit defaults to <name>.service\")
    (ok (config.services.router.unit == \"example-router.service\") \"unit override\")
    (ok (config.services.speech.needMiB == 3000 && config.services.images.needMiB == null) \"needMiB\")
    (ok (config.services.images.floorMiB == 0) \"floorMiB defaults to 0\")
    (ok (config.marginMiB == 512 && config.timeoutSeconds == 120 && config.settleSeconds == 15 && config.gpu == 0) \"defaults\")
    (ok (config.lockFile == \"/run/gpu-broker/lock\") \"lock file\")
    (ok (lib.hasSuffix \"/bin/gpu-broker\" good.config.cfg.gpu-broker.command) \"command is the CLI\")
    (ok (builtins.elem \"f /run/gpu-broker/lock 0666 root root - -\" good.config.systemd.tmpfiles.rules) \"lock tmpfile\")
    (ok (failing good == [ ]) \"a valid config raises nothing\")
    (ok (lib.any (lib.hasInfix \"own unit\") (failing dupUnit)) \"two services on one unit must fail\")
    (ok (lib.any (lib.hasInfix \"http://\") (failing badUrl)) \"a url without a scheme must fail\")
    (ok (config.services.other.url == null && config.services.other.busyCommand == \"/bin/true\") \"custom renders its commands, no url\")
    (ok (config.services.chat.kind == \"ollama\" && config.services.chat.busyCommand == null) \"ollama renders\")
    (ok (config.services.llm.kind == \"nixos-llm\" && config.services.llm.url == \"http://127.0.0.1:9005\") \"nixos-llm renders\")
    (ok (lib.any (lib.hasInfix \"chat: url is required\") (failing noUrl)) \"a non-custom service without url must fail\")
    (ok (lib.any (lib.hasInfix \"other: kind\") (failing customNoCmd)) \"custom without both commands must fail\")
    (ok (lib.any (lib.hasInfix \"images: busyCommand\") (failing cmdOnHttp)) \"commands on a non-custom kind must fail\")
  ];
  command = good.config.cfg.gpu-broker.command;
  config = config;
}"
echo
echo "EVAL TEST PASSED"
