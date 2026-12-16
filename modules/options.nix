# cfg.gpu-broker.* — the whole option surface.
{ lib, ... }:
let
  inherit (lib) mkOption mkEnableOption types;

  service =
    { name, ... }:
    {
      options = {
        kind = mkOption {
          type = types.enum [
            "llama-cpp"
            "ollama"
            "comfyui"
            "breeze-tts"
            "nixos-llm"
            "custom"
          ];
          description = ''
            How the broker talks to this service: how it tells busy from
            idle and how it asks it to free memory. llama-cpp (router
            mode of llama-server) and ollama are freed one model at a
            time. nixos-llm is the nixos-llm router with every provider
            behind it, freed by as much as is missing. custom is driven
            by busyCommand and freeCommand.
          '';
        };
        unit = mkOption {
          type = types.str;
          default = "${name}.service";
          defaultText = lib.literalExpression ''"<name>.service"'';
          description = ''
            The systemd unit whose processes are this service's GPU
            memory. For nixos-llm, the router's unit: the memory is in
            its providers' units, which the router names itself.
          '';
        };
        url = mkOption {
          type = types.nullOr types.str;
          default = null;
          example = "http://127.0.0.1:8080";
          description = ''
            Base URL of the service's HTTP API, reachable from wherever
            gpu-broker runs. Required for every kind but custom, whose
            commands get it as GPU_BROKER_URL when set.
          '';
        };
        busyCommand = mkOption {
          type = types.nullOr types.str;
          default = null;
          example = lib.literalExpression ''"''${pkgs.curl}/bin/curl -fs http://127.0.0.1:7860/idle"'';
          description = ''
            kind = "custom" only, and required there: tells whether the
            service is busy. Exit 0 idle, 1 busy; any other exit, or no
            answer within 10 s, counts as busy.

            Run through /bin/sh as whoever runs gpu-broker (a service's
            pre-load hook, a user's script), with GPU_BROKER_SERVICE,
            GPU_BROKER_URL and GPU_BROKER_MIB set. PATH may be minimal:
            use absolute paths.
          '';
        };
        freeCommand = mkOption {
          type = types.nullOr types.str;
          default = null;
          description = ''
            kind = "custom" only, and required there: asks the service to
            free its memory. Exit 0 means asked; whether memory actually
            went is read from the GPU. Run like busyCommand, and as any
            caller of gpu-broker: a command that only root may run fails
            for everyone else.
          '';
        };
        priority = mkOption {
          type = types.int;
          example = 100;
          description = ''
            Higher keeps its memory longer: when room is needed, idle
            holders are freed lowest priority first. Busy holders are
            never interrupted, whatever their priority.
          '';
        };
        floorMiB = mkOption {
          type = types.ints.unsigned;
          default = 0;
          example = 400;
          description = ''
            Memory this service keeps however idle it is, e.g. a CUDA
            context its free call never releases. A holder at or below
            it is not asked to free, and a free counts as done once the
            holder is down to it.
          '';
        };
        needMiB = mkOption {
          type = types.nullOr types.ints.positive;
          default = null;
          description = ''
            Memory this service asks for when it calls make-room without
            --need, e.g. from a pre-load hook. null makes --need (or
            --all) mandatory for it.
          '';
        };
      };
    };
in
{
  options.cfg.gpu-broker = {
    enable = mkEnableOption "gpu-broker, which frees idle services when another needs GPU memory";

    package = mkOption {
      type = types.package;
      description = "The gpu-broker CLI. Defaults to the one built from this repository.";
    };

    command = mkOption {
      type = types.str;
      readOnly = true;
      description = ''
        Absolute path of the CLI, already pointed at this system's
        config. For pre-load hooks and scripts whose PATH is minimal:
        "''${config.cfg.gpu-broker.command} make-room --for <service>".
      '';
    };

    gpu = mkOption {
      type = types.ints.unsigned;
      default = 0;
      description = "nvidia-smi index of the GPU the services share.";
    };

    marginMiB = mkOption {
      type = types.ints.unsigned;
      default = 512;
      description = "Headroom kept on top of every request, for allocator overhead and whatever else starts meanwhile.";
    };

    timeoutSeconds = mkOption {
      type = types.ints.positive;
      default = 120;
      description = "How long make-room waits for busy holders to become idle before giving up.";
    };

    settleSeconds = mkOption {
      type = types.ints.positive;
      default = 15;
      description = "How long a freed holder is given for the release to show up in nvidia-smi before the next one is asked.";
    };

    services = mkOption {
      type = types.attrsOf (types.submodule service);
      default = { };
      description = "The services sharing the GPU. Only these are ever asked to free memory.";
    };
  };
}
