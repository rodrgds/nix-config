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

    sops.secrets.hevy_party_client_id = { };
    sops.secrets.hevy_party_client_secret = { };
    sops.templates."hevy-party-env" = {
      content = ''
        PARTY_HEVY_CLIENT_ID='${config.sops.placeholder.hevy_party_client_id}'
        PARTY_HEVY_CLIENT_SECRET='${config.sops.placeholder.hevy_party_client_secret}'
      '';
      mode = "0400";
      restartUnits = [ "hevy-party.service" ];
    };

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
        PARTY_HEVY_REDIRECT_URI = "https://${origin}/api/hevy/callback";
        # Only this Hevy account sees /admin.
        PARTY_ADMINS = "rodrgds";
      };
      serviceConfig = {
        DynamicUser = true;
        StateDirectory = "hevy-party";
        StateDirectoryMode = "0700";
        UMask = "0077";
        EnvironmentFile = config.sops.templates."hevy-party-env".path;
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
