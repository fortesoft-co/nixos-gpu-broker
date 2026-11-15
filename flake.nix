{
  description = "Make room on a shared GPU: when one service needs memory, idle services holding it are asked to free it, lowest priority first, and busy ones are never interrupted.";

  outputs =
    { self }:
    {
      nixosModules = {
        gpu-broker = {
          key = "nixos-gpu-broker";
          imports = [ ./modules/gpu-broker.nix ];
        };
        default = self.nixosModules.gpu-broker;
      };
    };
}
