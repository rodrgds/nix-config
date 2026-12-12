{
  lib,
  config,
  pkgs,
  username,
  constants,
  ...
}:
let
  cfg = config.apps.anydesk;
  inherit (constants) isLinux;
  # Backport Nixpkgs #585213 until the pinned input includes it.
  anydesk = pkgs.anydesk.overrideAttrs (previous: {
    src =
      if previous.src.outputHash == "sha256-ImFfGsiqT5qy+nNE44NYvGIp5+C5c7e3+6BISDNgENs=" then
        pkgs.fetchurl {
          inherit (previous.src) urls;
          hash = "sha256-zS5P2eyTHZY7cBW8mQ2Q6M0lXcx9VZZTtpG3Bb6u7IQ=";
        }
      else
        previous.src;
  });
in
{
  options.apps.anydesk = {
    enable = lib.mkEnableOption "Enable AnyDesk";
  };

  config = lib.mkIf cfg.enable (
    lib.mkMerge [
      (lib.optionalAttrs isLinux {
        environment.systemPackages = [ anydesk ];
      })
    ]
  );
}
