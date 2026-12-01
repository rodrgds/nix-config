# Daily NASA Astronomy Picture of the Day wallpaper. The script fetches the
# image into ~/.cache/apod-wallpaper and sets it on every display (NSWorkspace
# on macOS, awww on Hyprland). Hyprland's session start prefers the cached
# `current` image over a random wallpaper (modules/scripts/show_random_wall.sh).
{
  lib,
  config,
  pkgs,
  username,
  constants,
  ...
}:
let
  cfg = config.apps.apod-wallpaper;
  inherit (constants) isDarwin isLinux homeDir;

  apodWallpaper = pkgs.writeShellApplication {
    name = "apod-wallpaper";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.curl
      pkgs.file
      pkgs.findutils
      pkgs.gnugrep
    ]
    ++ lib.optionals isLinux [ pkgs.awww ];
    text = builtins.readFile ./apod-wallpaper.sh;
  };
in
{
  options.apps.apod-wallpaper = {
    enable = lib.mkEnableOption "daily NASA APOD desktop wallpaper";
  };

  config = lib.mkIf cfg.enable (
    lib.mkMerge [
      {
        home-manager.users.${username}.home.packages = [ apodWallpaper ];
      }

      # Linux: daily timer, caught up after downtime, plus a run at login.
      (lib.optionalAttrs isLinux {
        home-manager.users.${username} = _: {
          systemd.user.services.apod-wallpaper = {
            Unit.Description = "Set NASA's Astronomy Picture of the Day as the wallpaper";
            Service = {
              Type = "oneshot";
              ExecStart = lib.getExe apodWallpaper;
            };
          };

          systemd.user.timers.apod-wallpaper = {
            Unit.Description = "Fetch NASA's Astronomy Picture of the Day daily";
            Timer = {
              # APOD changes at midnight US Eastern, before 07:00 in Lisbon.
              OnCalendar = "*-*-* 07:00:00";
              OnStartupSec = "1min";
              Persistent = true;
            };
            Install.WantedBy = [ "timers.target" ];
          };
        };
      })

      # Darwin: launchd runs it at login and daily; a run missed during sleep
      # fires on wake.
      (lib.optionalAttrs isDarwin {
        home-manager.users.${username}.launchd.agents.apod-wallpaper = {
          enable = true;
          config = {
            Label = "pt.rgo.apod-wallpaper";
            ProgramArguments = [ (lib.getExe apodWallpaper) ];
            RunAtLoad = true;
            StartCalendarInterval = [
              {
                Hour = 7;
                Minute = 0;
              }
            ];
            ProcessType = "Background";
            StandardOutPath = "${homeDir}/Library/Logs/apod-wallpaper.log";
            StandardErrorPath = "${homeDir}/Library/Logs/apod-wallpaper.log";
            EnvironmentVariables.HOME = homeDir;
          };
        };
      })
    ]
  );
}
