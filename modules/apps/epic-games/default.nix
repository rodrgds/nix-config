{
  config,
  lib,
  pkgs,
  constants,
  ...
}:
let
  cfg = config.apps.epic-games;
  launcher = pkgs.appimageTools.wrapType2 {
    pname = "epic-games-launcher";
    version = "preview-2026-12-03";
    src = pkgs.fetchurl {
      url = "https://launcher-public-service-prod06.ol.epicgames.com/launcher/api/installer/download/EpicGamesLauncher-x86_64.AppImage";
      hash = "sha256-tIZvBOy6kLjUYXP7avxd0fXuoMCkL+LOBzk3iURb3T8=";
    };
    # Wine loads libgnutls.so.30 at runtime for TLS.
    extraPkgs = pkgs: [ pkgs.gnutls ];
    profile = lib.optionalString cfg.disableNvRawAccessChains ''
      export VKD3D_DISABLE_EXTENSIONS=VK_NV_raw_access_chains
    '';
  };
in
{
  options.apps.epic-games.enable = lib.mkEnableOption "Epic Games Launcher preview";
  options.apps.epic-games.disableNvRawAccessChains = lib.mkEnableOption "the NVIDIA raw-access-chains GPU hang workaround for games launched through Epic";

  # Epic currently publishes its Linux launcher only for x86_64.
  config = lib.mkIf (cfg.enable && constants.isLinux) {
    assertions = [
      {
        assertion = pkgs.stdenv.hostPlatform.isx86_64;
        message = "Epic Games Launcher requires x86_64 Linux.";
      }
    ];
    environment.systemPackages = [
      launcher
      (pkgs.makeDesktopItem {
        name = "epic-games-launcher";
        desktopName = "Epic Games Launcher";
        exec = "epic-games-launcher %U";
        icon = "applications-games";
        categories = [ "Game" ];
      })
    ];
  };
}
