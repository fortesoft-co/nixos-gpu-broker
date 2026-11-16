# Implementation: renders the config, ships the CLI, and provides the
# lock directory. There is no daemon — every make-room run reads the GPU
# and the services afresh (tools/gpu_broker.py has the full contract).
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.cfg.gpu-broker;
  runDir = "/run/gpu-broker";

  configFile = pkgs.writeText "gpu-broker.json" (
    builtins.toJSON {
      inherit (cfg)
        gpu
        marginMiB
        timeoutSeconds
        settleSeconds
        ;
      lockFile = "${runDir}/lock";
      services = lib.mapAttrs (_: s: {
        inherit (s)
          kind
          unit
          url
          priority
          needMiB
          floorMiB
          busyCommand
          freeCommand
          ;
      }) cfg.services;
    }
  );

  # nvidia-smi comes with the driver, not with nixpkgs: found through the
  # system profile so callers with a minimal PATH (unit hooks) still see it
  wrapped = pkgs.writeShellScriptBin "gpu-broker" ''
    export GPU_BROKER_CONFIG="''${GPU_BROKER_CONFIG:-${configFile}}"
    export PATH="$PATH:/run/current-system/sw/bin"
    exec ${cfg.package}/bin/gpu-broker "$@"
  '';

  units = lib.mapAttrsToList (_: s: s.unit) cfg.services;
  services = lib.attrValues cfg.services;
  named = lib.mapAttrsToList (name: s: s // { inherit name; }) cfg.services;
  isCustom = s: s.kind == "custom";
in
{
  imports = [ ./options.nix ];

  config = lib.mkMerge [
    {
      cfg.gpu-broker.package = lib.mkDefault (
        pkgs.runCommand "gpu-broker" { } ''
          install -Dm755 ${../tools/gpu_broker.py} $out/bin/gpu-broker
          substituteInPlace $out/bin/gpu-broker \
            --replace-fail "#!/usr/bin/env python3" "#!${pkgs.python3.interpreter}"
        ''
      );
      cfg.gpu-broker.command = "${wrapped}/bin/gpu-broker";
    }

    (lib.mkIf cfg.enable {
      environment.systemPackages = [ wrapped ];
      environment.etc."gpu-broker/config.json".source = configFile;

      # the lock is shared by every caller: services' root hooks and users'
      # scripts alike, so the file is world-writable inside a root-owned dir
      systemd.tmpfiles.rules = [
        "d ${runDir} 0755 root root - -"
        "f ${runDir}/lock 0666 root root - -"
      ];

      assertions = [
        {
          assertion = lib.length units == lib.length (lib.unique units);
          message = "cfg.gpu-broker: every service needs its own unit — one unit's processes cannot belong to two services";
        }
        {
          assertion = lib.all (s: s.url == null || builtins.match "https?://.+" s.url != null) services;
          message = "cfg.gpu-broker: service urls must start with http:// or https://";
        }
        {
          assertion = lib.all (s: isCustom s || s.url != null) services;
          message = "cfg.gpu-broker: ${
            lib.concatMapStringsSep ", " (s: s.name) (lib.filter (s: !isCustom s && s.url == null) named)
          }: url is required for every kind but custom";
        }
        {
          assertion = lib.all (s: isCustom s -> s.busyCommand != null && s.freeCommand != null) services;
          message = "cfg.gpu-broker: ${
            lib.concatMapStringsSep ", " (s: s.name) (
              lib.filter (s: isCustom s && (s.busyCommand == null || s.freeCommand == null)) named
            )
          }: kind = \"custom\" needs busyCommand and freeCommand";
        }
        {
          assertion = lib.all (s: !isCustom s -> s.busyCommand == null && s.freeCommand == null) services;
          message = "cfg.gpu-broker: ${
            lib.concatMapStringsSep ", " (s: s.name) (
              lib.filter (s: !isCustom s && (s.busyCommand != null || s.freeCommand != null)) named
            )
          }: busyCommand and freeCommand are for kind = \"custom\" only";
        }
      ];
    })
  ];
}
