{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.vps.hosting.sites.personal;
  personalPort = 4321;
  # Tailnet-only listener for the Obsidian live preview.
  previewPort = 4322;
  # Published vault notes, pushed by rgo-nas (modules/shared/vault-publish).
  # The site reads them only when CONTENT_SOURCE is "vault".
  contentEnvironment = {
    CONTENT_DIR = "/var/lib/personal-site-content/current";
  }
  // lib.optionalAttrs (cfg.contentSource == "vault") { CONTENT_SOURCE = "vault"; };
  # Payload (the site's CMS, cms/ in the same repository). Its database and
  # uploads live in /var/lib/personal-cms, outside the checkout.
  cmsPort = 3100;
  cmsState = "/var/lib/personal-cms";
  cmsBackups = "/var/backup/personal-cms";

  buildPersonalSite = pkgs.writeShellScript "build-personal-site" ''
    set -euo pipefail
    exec 9>/run/personal-site-source.lock
    ${pkgs.util-linux}/bin/flock --exclusive 9

    if [ ! -d /var/lib/personal-site/.git ]; then
      ${pkgs.git}/bin/git clone --branch main --single-branch https://github.com/rodrgds/personal-website /var/lib/personal-site
    fi
    cd /var/lib/personal-site
    ${pkgs.git}/bin/git fetch --prune origin main
    ${pkgs.git}/bin/git reset --hard origin/main
    ${pkgs.git}/bin/git clean -fd

    # The CMS rebuilds only when cms/ changed. It stops while building, since
    # the build replaces the files the running server reads; the site serves
    # its cached copies meanwhile.
    cms_tree="$(${pkgs.git}/bin/git rev-parse HEAD:cms)"
    if [ "$(cat cms/.next/.built-tree 2>/dev/null)" != "$cms_tree" ]; then
      ${pkgs.systemd}/bin/systemctl stop personal-cms.service || true
      (cd cms && ${pkgs.bun}/bin/bun install --frozen-lockfile && ${pkgs.bun}/bin/bun run build)
      echo "$cms_tree" > cms/.next/.built-tree
    fi

    # The site build prerenders pages that read the CMS.
    ${pkgs.systemd}/bin/systemctl start personal-cms.service
    ${waitForCms}

    ${pkgs.bun}/bin/bun install --frozen-lockfile
    ${pkgs.bun}/bin/bun run build
  '';

  syncPersonalData =
    source:
    pkgs.writeShellScript "sync-personal-data-${source}" ''
      set -euo pipefail
      exec 9>/run/personal-site-source.lock
      ${pkgs.util-linux}/bin/flock --exclusive 9
      cd /var/lib/personal-site
      exec ${pkgs.bun}/bin/bun run personal-data sync --source ${source}
    '';

  reconcilePersonalData = pkgs.writeShellScript "reconcile-personal-data" ''
    set -euo pipefail
    exec 9>/run/personal-site-source.lock
    ${pkgs.util-linux}/bin/flock --exclusive 9
    cd /var/lib/personal-site
    exec ${pkgs.bun}/bin/bun run personal-data sync --source all --full
  '';

  waitForCms = pkgs.writeShellScript "wait-for-personal-cms" ''
    set -euo pipefail
    exec ${pkgs.curl}/bin/curl \
      --fail \
      --silent \
      --show-error \
      --output /dev/null \
      --retry 90 \
      --retry-all-errors \
      --retry-delay 2 \
      --retry-max-time 300 \
      --max-time 5 \
      http://127.0.0.1:${toString cmsPort}/api/users/me
  '';

  # A consistent copy of the CMS database and its uploads, seven kept.
  backupCms = pkgs.writeShellScript "backup-personal-cms" ''
    set -euo pipefail
    timestamp="$(${pkgs.coreutils}/bin/date --utc +%Y%m%dT%H%M%SZ)"
    archive="${cmsBackups}/personal-cms-$timestamp.tar.gz"
    temporary="$(${pkgs.coreutils}/bin/mktemp -d "${cmsBackups}/.backup-XXXXXXXX")"
    cleanup() {
      ${pkgs.coreutils}/bin/rm -rf -- "$temporary"
      if [ ! -f "$archive.sha256" ]; then
        ${pkgs.coreutils}/bin/rm --force -- "$archive"
      fi
    }
    trap cleanup EXIT

    ${pkgs.sqlite}/bin/sqlite3 -cmd ".timeout 30000" ${cmsState}/cms.db ".backup '$temporary/cms.db'"
    ${pkgs.gnutar}/bin/tar --create --gzip --file "$archive" \
      --directory "$temporary" cms.db \
      --directory ${cmsState} media
    ${pkgs.coreutils}/bin/sha256sum "$archive" > "$archive.sha256"

    ${pkgs.findutils}/bin/find ${cmsBackups} -maxdepth 1 -type f -name 'personal-cms-*.tar.gz' -printf '%T@ %p\n' \
      | ${pkgs.coreutils}/bin/sort --numeric-sort --reverse \
      | ${pkgs.coreutils}/bin/tail --lines=+8 \
      | ${pkgs.gawk}/bin/awk '{ sub(/^[^ ]+ /, ""); print }' \
      | while read -r stale; do
          ${pkgs.coreutils}/bin/rm --force -- "$stale" "$stale.sha256"
        done
  '';

  mkSyncService = source: {
    description = "Sync ${source} into the personal CMS";
    after = [
      "network-online.target"
      "personal-site.service"
      "personal-cms.service"
    ];
    wants = [ "network-online.target" ];
    serviceConfig = {
      Type = "oneshot";
      EnvironmentFile = config.sops.templates."personal-site-env".path;
      WorkingDirectory = "/var/lib/personal-site";
      ExecStartPre = waitForCms;
      ExecStart = syncPersonalData source;
      TimeoutStartSec = "30min";
      Nice = 5;
      PrivateTmp = true;
      NoNewPrivileges = true;
    };
  };

  mkSyncTimer = interval: bootDelay: {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnBootSec = bootDelay;
      OnUnitActiveSec = interval;
      Persistent = true;
      RandomizedDelaySec = "5min";
    };
  };
in
{
  options.vps.hosting.sites.personal = {
    enable = lib.mkEnableOption "Enable the personal website";
    contentSource = lib.mkOption {
      type = lib.types.enum [
        "payload"
        "vault"
      ];
      default = "payload";
      description = ''
        Where the site reads posts and pages: the Payload CMS, or the snapshot
        of published vault notes in /var/lib/personal-site-content/current.
        The CMS keeps running either way.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    sops.secrets = lib.genAttrs [
      "website_github_access_token"
      "website_hevy_api_key"
      "website_trakt_client_id"
      "website_trakt_client_secret"
      "website_tmdb_api_key"
      "website_personal_data_api_key"
      "website_openrouter_api_key"
      "website_wetrakr_client_id"
      "website_wetrakr_client_secret"
      "website_openpost_api_token"
      "website_listenbrainz_token"
      "website_payload_secret"
      "website_payload_api_key"
      "website_refresh_secret"
      # The CMS admin login (named for Directus, which had it first).
      "directus_admin_email"
      "directus_admin_password"
    ] (_: { });

    sops.templates."personal-cms-env" = {
      content = ''
        PAYLOAD_SECRET=${config.sops.placeholder.website_payload_secret}
        DATABASE_URL=file:${cmsState}/cms.db
        MEDIA_DIR=${cmsState}/media
        ADMIN_EMAIL=${config.sops.placeholder.directus_admin_email}
        ADMIN_PASSWORD=${config.sops.placeholder.directus_admin_password}
        SITE_API_KEY=${config.sops.placeholder.website_payload_api_key}
        SITE_REFRESH_URL=http://127.0.0.1:${toString personalPort}/api/refresh
        SITE_REFRESH_SECRET=${config.sops.placeholder.website_refresh_secret}
        NODE_ENV=production
      '';
      owner = "personal-cms";
      mode = "0400";
    };

    sops.templates."personal-site-env" = {
      content = ''
        GITHUB_ACCESS_TOKEN=${config.sops.placeholder.website_github_access_token}
        HEVY_API_KEY=${config.sops.placeholder.website_hevy_api_key}
        LISTENBRAINZ_USERNAME=rodrgds
        LISTENBRAINZ_TOKEN=${config.sops.placeholder.website_listenbrainz_token}
        TRAKT_CLIENT_ID=${config.sops.placeholder.website_trakt_client_id}
        TRAKT_CLIENT_SECRET=${config.sops.placeholder.website_trakt_client_secret}
        TMDB_API_KEY=${config.sops.placeholder.website_tmdb_api_key}
        PAYLOAD_URL=http://127.0.0.1:${toString cmsPort}
        PAYLOAD_API_KEY=${config.sops.placeholder.website_payload_api_key}
        SITE_REFRESH_SECRET=${config.sops.placeholder.website_refresh_secret}
        PERSONAL_DATA_API_KEY=${config.sops.placeholder.website_personal_data_api_key}
        OPENROUTER_API_KEY=${config.sops.placeholder.website_openrouter_api_key}
        WETRAKR_CLIENT_ID=${config.sops.placeholder.website_wetrakr_client_id}
        WETRAKR_CLIENT_SECRET=${config.sops.placeholder.website_wetrakr_client_secret}
        OPENPOST_URL=https://app.openpo.st
        OPENPOST_API_TOKEN=${config.sops.placeholder.website_openpost_api_token}
        HOST=127.0.0.1
        PORT=${toString personalPort}
        NODE_ENV=production
      '';
      mode = "0600";
    };

    systemd.services.personal-site = {
      description = "Personal Astro Website Build";
      after = [ "network.target" ];
      wantedBy = [ "multi-user.target" ];

      environment = {
        NODE_OPTIONS = "--max-old-space-size=3072";
        TYPST_PACKAGE_CACHE_PATH = "/var/cache/personal-site/typst";
      }
      // contentEnvironment;

      path = [
        pkgs.bun
        pkgs.git
        pkgs.nodejs
        pkgs.typst
        pkgs.vips
        pkgs.glib
        pkgs.cairo
        pkgs.pango
        pkgs.util-linux
      ];

      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        EnvironmentFile = config.sops.templates."personal-site-env".path;
        CacheDirectory = "personal-site";
        StateDirectory = "personal-site";
        WorkingDirectory = "/var/lib/personal-site";
        MemoryHigh = "3G";
        MemoryMax = "4G";

        ExecStart = buildPersonalSite;
        ExecStartPost = [
          "${pkgs.systemd}/bin/systemctl --no-block try-restart personal-site-run.service"
        ];
      };
    };

    systemd.services.personal-data-sync-listenbrainz = mkSyncService "listenbrainz";
    systemd.services.personal-data-sync-hevy = mkSyncService "hevy";
    systemd.services.personal-data-sync-github = mkSyncService "github";
    systemd.services.personal-data-sync-leetcode = mkSyncService "leetcode";
    systemd.services.personal-data-sync-wetrakr = mkSyncService "wetrakr";
    systemd.services.personal-data-sync-bluesky = mkSyncService "bluesky";
    systemd.services.personal-data-sync-weather = mkSyncService "weather";
    systemd.services.personal-data-reconcile = mkSyncService "all" // {
      description = "Reconcile all personal activity sources";
      serviceConfig = (mkSyncService "all").serviceConfig // {
        ExecStart = reconcilePersonalData;
        TimeoutStartSec = "60min";
      };
    };

    systemd.timers = {
      personal-data-sync-listenbrainz = mkSyncTimer "15min" "5min";
      personal-data-sync-hevy = mkSyncTimer "4h" "15min";
      personal-data-sync-github = mkSyncTimer "6h" "25min";
      personal-data-sync-leetcode = mkSyncTimer "6h" "35min";
      personal-data-sync-wetrakr = mkSyncTimer "2h" "40min";
      personal-data-sync-bluesky = mkSyncTimer "1h" "45min";
      personal-data-sync-weather = mkSyncTimer "6h" "50min";
      personal-data-reconcile = {
        wantedBy = [ "timers.target" ];
        timerConfig = {
          OnCalendar = "Sun *-*-* 04:00:00";
          Persistent = true;
          RandomizedDelaySec = "20min";
        };
      };
    };

    users.users.personal-cms = {
      isSystemUser = true;
      group = "personal-cms";
      home = cmsState;
    };
    users.groups.personal-cms = { };

    systemd.tmpfiles.rules = [ "d ${cmsBackups} 0700 root root -" ];

    systemd.services.personal-cms = {
      description = "Personal site CMS (Payload)";
      # Not ordered after personal-site: the site build starts the CMS and
      # waits for it, since prerendered pages read it.
      after = [ "network.target" ];
      wantedBy = [ "multi-user.target" ];

      path = [ pkgs.nodejs ];

      environment = {
        # sharp and libsql ship prebuilt binaries linked against libstdc++.
        LD_LIBRARY_PATH = lib.makeLibraryPath [ pkgs.stdenv.cc.cc.lib ];
        NEXT_TELEMETRY_DISABLED = "1";
      };

      serviceConfig = {
        Type = "simple";
        User = "personal-cms";
        Group = "personal-cms";
        EnvironmentFile = config.sops.templates."personal-cms-env".path;
        StateDirectory = "personal-cms";
        StateDirectoryMode = "0700";
        WorkingDirectory = "/var/lib/personal-site/cms";
        # Migrations in cms/src/migrations run as it starts.
        ExecStart = "${pkgs.nodejs}/bin/node node_modules/next/dist/bin/next start --port ${toString cmsPort} --hostname 127.0.0.1";
        Restart = "always";
        RestartSec = "5s";
        # Node exits 143 on SIGTERM.
        SuccessExitStatus = [ 143 ];
        NoNewPrivileges = true;
        PrivateTmp = true;
        ProtectHome = true;
        ProtectSystem = "strict";
        ReadWritePaths = [ cmsState ];
        UMask = "0077";
      };
    };

    systemd.services.personal-cms-backup = {
      description = "Back up the personal CMS database and uploads";
      after = [ "personal-cms.service" ];
      path = [ pkgs.gzip ];
      serviceConfig = {
        Type = "oneshot";
        ExecStart = backupCms;
        Nice = 10;
        IOSchedulingClass = "idle";
        PrivateTmp = true;
        NoNewPrivileges = true;
      };
    };

    # The NAS module sends personal-cms-backup there instead; this checks the
    # newest copy on the NAS restores.
    systemd.timers.personal-cms-backup-check = {
      description = "Weekly personal CMS restore check";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "Sun *-*-* 05:00:00";
        Persistent = true;
        RandomizedDelaySec = "30min";
      };
    };

    systemd.timers.personal-cms-backup = {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "*-*-* 03:40:00";
        Persistent = true;
        RandomizedDelaySec = "20min";
      };
    };

    systemd.services.personal-site-run = {
      description = "Personal Astro Website Server";
      after = [
        "personal-site.service"
        "personal-cms.service"
      ];
      wantedBy = [ "multi-user.target" ];
      wants = [ "personal-site.service" ];

      path = [
        pkgs.bun
        pkgs.typst
      ];

      environment = {
        LD_LIBRARY_PATH = lib.makeLibraryPath [ pkgs.stdenv.cc.cc.lib ];
        TYPST_PACKAGE_CACHE_PATH = "/var/cache/personal-site-runtime/typst";
      }
      // contentEnvironment;

      serviceConfig = {
        Type = "simple";
        # Runtime only reads the root-owned checkout and talks to the CMS.
        # Keep source builds/syncs separate from the public server identity.
        DynamicUser = true;
        User = "personal-site-runtime";
        EnvironmentFile = config.sops.templates."personal-site-env".path;
        CacheDirectory = "personal-site-runtime";
        WorkingDirectory = "/var/lib/personal-site";
        ExecStart = "${pkgs.bun}/bin/bun run dist/server/entry.mjs";
        Restart = "always";
        NoNewPrivileges = true;
        PrivateTmp = true;
        ProtectHome = true;
        ProtectSystem = "strict";
        UMask = "0077";
      };
    };

    vps.caddy.internalPorts = {
      personal = personalPort;
      personal-cms = cmsPort;
    };

    # The CMS admin, for Tailnet peers only (like Directus before it).
    services.caddy.virtualHosts."cms.rgo.pt" = {
      logFormat = config.vps.caddy.accessLogFor "cms.rgo.pt";
      extraConfig = ''
        @outsideTailnet {
          not remote_ip 100.64.0.0/10 fd7a:115c:a1e0::/48 127.0.0.1 ::1
        }
        respond @outsideTailnet 403
        request_body {
          max_size 200MB
        }
        reverse_proxy 127.0.0.1:${toString cmsPort}

        header {
          Strict-Transport-Security "max-age=31536000; includeSubDomains; preload"
          X-Content-Type-Options "nosniff"
          X-Frame-Options "SAMEORIGIN"
          Referrer-Policy "strict-origin-when-cross-origin"
        }
      '';
    };

    services.caddy.virtualHosts."rgo.pt" = {
      logFormat = config.vps.caddy.accessLogFor "rgo.pt";
      extraConfig = ''
        # Compress HTML, JS, CSS and JSON; the boot's three.js chunk and the
        # /now globe scripts are several times smaller over the wire.
        encode zstd gzip

        header {
          Strict-Transport-Security "max-age=31536000"
          X-Content-Type-Options "nosniff"
          Referrer-Policy "strict-origin-when-cross-origin"
          defer
        }

        handle /_astro/* {
          root * /var/lib/personal-site/dist/client
          header Cache-Control "public, max-age=31536000, immutable"
          # Obsidian's live preview shows pages in a sandboxed iframe (an
          # opaque origin), which loads fonts and module scripts with CORS.
          header Access-Control-Allow-Origin "*"
          file_server
        }

        handle {
          reverse_proxy 127.0.0.1:${toString personalPort} {
            # Only the tailnet preview listener below may set it.
            header_up -X-Rgo-Preview
          }
        }
      '';
    };

    # Live preview for the rgo-site Obsidian plugin: POST /_preview renders a
    # draft note's page (docs/vault-content.md in the website repository).
    # Tailnet peers only: the firewall opens the port on tailscale0 alone and
    # Caddy refuses other sources. Plain HTTP inside WireGuard; listening on
    # every address keeps Caddy starting before Tailscale is up.
    networking.firewall.interfaces.tailscale0.allowedTCPPorts = [ previewPort ];
    services.caddy.virtualHosts."http://:${toString previewPort}" = {
      logFormat = config.vps.caddy.accessLogFor "preview";
      extraConfig = ''
        @outsideTailnet {
          not remote_ip 100.64.0.0/10 fd7a:115c:a1e0::/48
        }
        respond @outsideTailnet 403

        @preview {
          method POST
          path /_preview
        }
        handle @preview {
          request_body {
            max_size 3MB
          }
          reverse_proxy 127.0.0.1:${toString personalPort} {
            header_up X-Rgo-Preview 1
          }
        }
        respond 404
      '';
    };
  };
}
