{
  description = "GPU preference utility for GNOME on Wayland";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.11";

  outputs = { self, nixpkgs, ... }:
    let
      system = "x86_64-linux";
      pkgs = nixpkgs.legacyPackages.${system};
      package = pkgs.callPackage ./nix/package.nix { };
    in
    {
      nixosModules.default = import ./nix/module.nix;
      packages.${system} = {
        gpu-switcher = package;
        default = package;
      };
      checks.${system} = {
        installed = pkgs.callPackage ./nix/check-installed.nix { inherit package; };
        nixos-switching = pkgs.callPackage ./nix/check-switching.nix {
          gpuSwitcherModule = self.nixosModules.default;
        };
      };
    };
}
