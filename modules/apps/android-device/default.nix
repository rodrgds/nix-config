# adb and scrcpy for managing a physical Android phone over USB or wireless
# debugging, without the full SDK that `apps.android-sdk` installs.
{
  lib,
  config,
  pkgs,
  ...
}:
{
  options.apps.android-device.enable = lib.mkEnableOption "adb and scrcpy for a physical Android phone";

  config = lib.mkIf config.apps.android-device.enable {
    environment.systemPackages = [
      pkgs.android-tools
      pkgs.scrcpy
    ];
  };
}
