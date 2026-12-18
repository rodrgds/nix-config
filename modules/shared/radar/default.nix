# Radar VPS facts exporter
#
# radar-facts.service (root, every 5 minutes) snapshots actionable VPS health
# to /run/radar-facts/facts.json: failed units, expected-container state,
# NAS backup receipts for every expected dataset, restore drills, the vault
# publishing receiver, OOM kills, webhook deploy failures/rollbacks, Caddy
# certificate errors and Tailscale key expiry. radar-facts-http serves that one
# read-only file on the Tailscale IP only (like vps.glances) for the NAS Radar
# aggregator. Linux-only: it is imported by hosts/rgo-vps alone.
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.vps.radarFacts;
  python = pkgs.python3;
  factsFile = "/run/radar-facts/facts.json";

  # nas-backup owns the expected dataset list; read it back from its freshness
  # check (`... check montra-db:gzip openpost-db:gzip ...`) instead of
  # duplicating the enable conditions here.
  freshnessExec = config.systemd.services.nas-backup-freshness.serviceConfig.ExecStart or "";
  freshnessArgs = builtins.match ".* check (.*)" freshnessExec;
  expectedDatasets =
    if freshnessArgs == null then
      [ ]
    else
      builtins.filter (arg: arg != "") (
        map (lib.removePrefix "'") (
          map (lib.removeSuffix "'") (lib.splitString " " (builtins.head freshnessArgs))
        )
      );

  expectedContainers = lib.attrNames (
    lib.filterAttrs (_: container: container.autoStart) config.virtualisation.oci-containers.containers
  );

  personalSite = config.vps.hosting.sites.personal.enable;
  openpostCloud = config.vps.openpost.enable && config.vps.openpost.edition == "cloud";

  # Mirrors the webhook routes in modules/hosting/deployments; only used to
  # split deploy-<route>-<delivery>.service unit names.
  deployRoutes =
    lib.optional personalSite "personal-website"
    ++ lib.optional config.vps.openpost.enable "openpost"
    ++ lib.optional config.vps.montra.enable "montra"
    ++ lib.optional config.vps.unprompted.enable "unprompted"
    ++ lib.optional config.vps.openfloat.enable "openfloat";

  factsConfig = pkgs.writeText "radar-facts.json" (
    builtins.toJSON {
      inherit expectedDatasets expectedContainers deployRoutes;
      receiptsDir = "/var/lib/nas-backup/receipts";
      restoreDrillFile = if openpostCloud then "/var/backup/openpost/restore-drill-latest.json" else null;
      restoreDrillUnit = "openpost-restore-drill.service";
      restoreCheckUnits = lib.optional personalSite "personal-cms-backup-check.service";
      siteContentRoot = if personalSite then "/var/lib/personal-site-content" else null;
      siteContentUnit = "personal-site-content.service";
      personalCmsDb = if personalSite then "/var/lib/personal-cms/cms.db" else null;
      personalSyncSources = lib.optionals personalSite [
        "listenbrainz"
        "hevy"
        "github"
        "leetcode"
        "wetrakr"
        "bluesky"
        "weather"
      ];
    }
  );

  serveScript = pkgs.writeText "radar-facts-serve.py" ''
    import http.server
    import socket
    import sys
    from pathlib import Path

    HOST = sys.argv[1]
    PORT = int(sys.argv[2])
    FACTS = Path(sys.argv[3])
    # IP_FREEBIND: bind the Tailscale address even before tailscaled has
    # assigned it at boot, instead of failing with EADDRNOTAVAIL.
    IP_FREEBIND = getattr(socket, "IP_FREEBIND", 15)


    class Server(http.server.ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

        def server_bind(self):
            self.socket.setsockopt(socket.IPPROTO_IP, IP_FREEBIND, 1)
            super().server_bind()


    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = "radar-facts"
        sys_version = ""
        timeout = 10

        def _send(self, code, body):
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_GET(self):
            if self.path == "/healthz":
                self._send(200, b'{"ok":true}\n')
                return
            if self.path != "/facts.json":
                self._send(404, b'{"error":"not found"}\n')
                return
            try:
                body = FACTS.read_bytes()
            except OSError:
                self._send(503, b'{"error":"facts not ready"}\n')
                return
            self._send(200, body)

        do_HEAD = do_GET

        def log_message(self, format, *args):
            return


    Server((HOST, PORT), Handler).serve_forever()
  '';

  loopback = cfg.bindAddress == "127.0.0.1";
  # Tailscale's CGNAT range 100.64.0.0/10.
  tailscaleAddress =
    builtins.match "100\\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\\.[0-9]{1,3}\\.[0-9]{1,3}" cfg.bindAddress
    != null;
in
{
  options.vps.radarFacts = {
    enable = lib.mkEnableOption "Expose read-only VPS health facts on Tailscale for Radar";

    bindAddress = lib.mkOption {
      type = lib.types.str;
      default = "127.0.0.1";
      description = "IPv4 address to bind the facts HTTP server to: 127.0.0.1 or this host's Tailscale IP.";
    };

    port = lib.mkOption {
      type = lib.types.port;
      default = 9109;
      description = "Tailscale-only port serving /facts.json.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = loopback || tailscaleAddress;
        message = "vps.radarFacts.bindAddress must be 127.0.0.1 or a Tailscale (100.64.0.0/10) IPv4 address, never a public or wildcard address.";
      }
      {
        assertion = !(config.systemd.services ? nas-backup-freshness) || expectedDatasets != [ ];
        message = "vps.radarFacts could not read the expected NAS backup datasets from nas-backup-freshness; update the parser in modules/shared/radar.";
      }
    ];

    systemd.tmpfiles.rules = [
      "d /run/radar-facts 0755 root root -"
    ];

    users.users.radar-facts = {
      isSystemUser = true;
      group = "radar-facts";
    };
    users.groups.radar-facts = { };

    # Root is needed: receipts (/var/lib/nas-backup, 0700), the drill evidence
    # (0600), the site-content incoming tree (0700 site-content) and rootful
    # Podman. Everything else is locked down; it only writes /run/radar-facts.
    systemd.services.radar-facts = {
      description = "Snapshot VPS health facts for Radar";
      path = [
        pkgs.systemd
        pkgs.podman
      ]
      ++ lib.optional config.services.tailscale.enable config.services.tailscale.package;
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${python}/bin/python3 -I ${./vps_facts.py} --out ${factsFile} --config ${factsConfig}";
        TimeoutStartSec = "60s";
        Nice = 10;
        IOSchedulingClass = "idle";
        MemoryMax = "256M";
        TasksMax = 64;
        UMask = "0022";
        NoNewPrivileges = true;
        PrivateTmp = true;
        ProtectSystem = "strict";
        # Rootful Podman reads its config under /root; never writes there.
        ProtectHome = "read-only";
        # Podman takes locks and updates state even for `podman ps`.
        ReadWritePaths = [
          "/run/radar-facts"
          "-/var/lib/containers"
          "-/run/containers"
          "-/run/libpod"
        ];
        ProtectKernelTunables = true;
        ProtectKernelModules = true;
        ProtectClock = true;
        ProtectHostname = true;
        RestrictRealtime = true;
        LockPersonality = true;
        RestrictAddressFamilies = [
          "AF_UNIX"
          "AF_NETLINK"
          "AF_INET"
          "AF_INET6"
        ];
        IPAddressDeny = "any";
        SystemCallArchitectures = "native";
      };
    };

    systemd.timers.radar-facts = {
      description = "Snapshot VPS health facts every 5 minutes";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnBootSec = "45s";
        # Also run right after a rebuild starts the timer, not 5 minutes later.
        OnActiveSec = "10s";
        OnUnitActiveSec = "5m";
        AccuracySec = "15s";
        Unit = "radar-facts.service";
      };
    };

    systemd.services.radar-facts-http = {
      description = "Serve read-only Radar VPS facts over Tailscale";
      after = [
        "network-online.target"
        "tailscaled.service"
      ];
      wants = [ "network-online.target" ];
      wantedBy = [ "multi-user.target" ];
      # Never give up retrying the bind after a boot or tailscaled restart.
      startLimitIntervalSec = 0;
      serviceConfig = {
        User = "radar-facts";
        Group = "radar-facts";
        ExecStart = "${python}/bin/python3 -I ${serveScript} ${lib.escapeShellArg cfg.bindAddress} ${toString cfg.port} ${factsFile}";
        Restart = "always";
        RestartSec = 5;
        MemoryMax = "64M";
        TasksMax = 32;
        NoNewPrivileges = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateTmp = true;
        PrivateDevices = true;
        PrivateIPC = true;
        ProtectKernelTunables = true;
        ProtectKernelModules = true;
        ProtectKernelLogs = true;
        ProtectControlGroups = true;
        ProtectClock = true;
        ProtectHostname = true;
        ProtectProc = "invisible";
        ProcSubset = "pid";
        RestrictNamespaces = true;
        RestrictRealtime = true;
        RestrictSUIDSGID = true;
        LockPersonality = true;
        MemoryDenyWriteExecute = true;
        CapabilityBoundingSet = [ "" ];
        AmbientCapabilities = [ "" ];
        ReadOnlyPaths = [ "/run/radar-facts" ];
        RestrictAddressFamilies = [
          "AF_INET"
          "AF_INET6"
        ];
        # Only localhost and Tailscale peers may connect.
        IPAddressAllow = [
          "localhost"
          "100.64.0.0/10"
        ];
        IPAddressDeny = "any";
        SystemCallFilter = [ "@system-service" ];
        SystemCallArchitectures = "native";
        UMask = "0077";
      };
    };

    networking.firewall.interfaces.tailscale0.allowedTCPPorts = lib.optional (!loopback) cfg.port;
  };
}
