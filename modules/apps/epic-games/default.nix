{
  config,
  lib,
  pkgs,
  constants,
  username,
  ...
}:
let
  cfg = config.apps.epic-games;
  inherit (constants) isLinux homeDir;
  appImage = "${homeDir}/.local/share/epic-games-launcher/EpicGamesLauncher.AppImage";
  # The same runtime handles menu launches and the vendor updater's restart.
  runner = pkgs.appimage-run.override {
    extraPkgs = pkgs: [ pkgs.gnutls ];
  };
  bootstrap = pkgs.writeShellApplication {
    name = "epic-games-bootstrap";
    runtimeInputs = with pkgs; [
      coreutils
      curl
      util-linux
    ];
    text = builtins.readFile ./bootstrap.sh;
  };
  launcher = pkgs.writeShellApplication {
    name = "epic-games-launcher";
    text = ''
      ${lib.getExe bootstrap} ${lib.escapeShellArg appImage}
      # Epic installs updates with rename(), which must stay on one mount.
      export TMPDIR=${lib.escapeShellArg "${homeDir}/.local/share/epic-games-launcher/tmp"}
      mkdir -p "$TMPDIR"
      ${lib.optionalString cfg.disableNvRawAccessChains ''
        export VKD3D_DISABLE_EXTENSIONS=VK_NV_raw_access_chains
      ''}
      exec ${lib.getExe runner} ${lib.escapeShellArg appImage} "$@"
    '';
  };
in
{
  options.apps.epic-games.enable = lib.mkEnableOption "Epic Games Launcher preview";
  options.apps.epic-games.disableNvRawAccessChains = lib.mkEnableOption "the NVIDIA raw-access-chains GPU hang workaround for games launched through Epic";

  # Epic currently publishes its Linux launcher only for x86_64.
  config = lib.mkIf cfg.enable (
    lib.optionalAttrs isLinux {
      assertions = [
        {
          assertion = pkgs.stdenv.hostPlatform.isx86_64;
          message = "Epic Games Launcher requires x86_64 Linux.";
        }
      ];
      programs.appimage = {
        enable = true;
        binfmt = true;
        package = runner;
      };
      # Nix owns the runtime; Epic replaces its writable AppImage during updates.
      home-manager.users.${username} = { lib, ... }: {
        home.activation.epicGamesBootstrap = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
          ${lib.getExe bootstrap} ${lib.escapeShellArg appImage} || echo "epic-games: first install failed; launching Epic will retry" >&2
        '';
      };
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
    }
  );
}
