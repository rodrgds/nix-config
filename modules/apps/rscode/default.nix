# RSCode, VS Code rebuilt in Rust (https://rscode.app).
# - macOS: the Homebrew cask is marked auto_updates, so the app updates itself.
# - Linux: upstream ships no updater, so the package comes from its flake,
#   which repackages the prebuilt release tarball (no source build).
{
  config,
  constants,
  inputs,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.apps.rscode;
  inherit (constants) isDarwin isLinux;
in
{
  options.apps.rscode.enable = lib.mkEnableOption "RSCode editor";

  config = lib.mkIf cfg.enable (
    lib.mkMerge [
      (lib.optionalAttrs isDarwin {
        homebrew.casks = [ "rscode" ];
      })
      (lib.optionalAttrs isLinux {
        environment.systemPackages = [
          inputs.rscode.packages.${pkgs.stdenv.hostPlatform.system}.default
        ];
      })
    ]
  );
}
