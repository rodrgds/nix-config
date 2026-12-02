{
  lib,
  config,
  pkgs,
  username,
  constants,
  ...
}:
let
  cfg = config.apps.rescrobbled;
  inherit (constants) isLinux;
in
{
  options.apps.rescrobbled = {
    enable = lib.mkEnableOption "Enable Rescrobbled";
  };

  config = lib.mkIf cfg.enable {
    home-manager.users.${username} =
      { config, ... }:
      {
        sops.secrets = lib.optionalAttrs isLinux {
          listenbrainz_token = { };
        };

        home.packages = [ pkgs.rescrobbled ];

        systemd.user.services.rescrobbled = lib.mkIf isLinux {
          Unit = {
            Description = "MPRIS scrobbler daemon";
            After = [
              "graphical-session.target"
              "sops-nix.service"
            ];
            Requires = [ "sops-nix.service" ];
          };
          Install = {
            WantedBy = [ "default.target" ];
          };
          Service = {
            ExecStart = "${pkgs.rescrobbled}/bin/rescrobbled";
            Restart = "always";
            RestartSec = "5s";
          };
        };

        sops.templates."rescrobbled-config.toml" = lib.mkIf isLinux {
          content = ''
            listenbrainz-token = "${config.sops.placeholder.listenbrainz_token}"
            player-whitelist = [ "chromium" ]
            min-play-time = 30
          '';
          path = "/home/${username}/.config/rescrobbled/config.toml";
        };
      };
  };
}
