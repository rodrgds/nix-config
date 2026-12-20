{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.vps.hosting.sites.hevyParty;
  origin = "hevy-party.rgo.pt";
  port = 3218;
in
{
  options.vps.hosting.sites.hevyParty.enable = lib.mkEnableOption "Hevy Party real-time game";

  config = lib.mkIf cfg.enable {
    vps.caddy.internalPorts.${origin} = port;
    vps.caddy.cloudflareOnlyHosts = [ origin ];

    # The deployer can stage a release. Only the authenticated hook promotes it.
    systemd.tmpfiles.rules = [
      "d /srv/hevy-party 0755 root root -"
      "d /srv/hevy-party/releases 0755 rgo users -"
    ];
    systemd.services.hevy-party = {
      description = "Hevy Party room server";
      wantedBy = [ "multi-user.target" ];
      after = [ "network.target" ];
      unitConfig.ConditionPathExists = "/srv/hevy-party/current/server.js";
      environment = {
        HOST = "127.0.0.1";
        PORT = toString port;
        PARTY_ORIGIN = "https://${origin}";
      };
      serviceConfig = {
        DynamicUser = true;
        WorkingDirectory = "/srv/hevy-party/current";
        ExecStart = "${pkgs.bun}/bin/bun server.js";
        Restart = "on-failure";
        RestartSec = 2;
        NoNewPrivileges = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateTmp = true;
        PrivateDevices = true;
        ProtectKernelModules = true;
        ProtectKernelTunables = true;
        RestrictAddressFamilies = [
          "AF_UNIX"
          "AF_INET"
          "AF_INET6"
        ];
        MemoryMax = "512M";
        TasksMax = 64;
      };
    };
  };
}
