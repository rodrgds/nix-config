# OpenFloat, the LBAW 2026/27 group 2621 auction marketplace (getopenfloat/openfloat).
# A demo deployment for course assessment, not a production service: one
# Laravel container and its PostgreSQL, without backups. GitHub Actions pushes
# the image and the signed deployment hook pulls it (modules/hosting/deployments).
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.vps.openfloat;
  port = 8095;
  databaseRoles = import ../_postgres-roles.nix {
    inherit lib pkgs;
    service = "openfloat";
    applicationPasswordFile = "/run/secrets/postgres_password";
    adminPasswordFile = "/run/secrets/admin_password";
  };
  # Reset the schema and load the course SQL shipped in the image, as
  # `php artisan db:seed` does with DB_SEED_SCHEMA=true. Destroys all app data.
  reseed = pkgs.writeShellScriptBin "openfloat-reseed" ''
    set -euo pipefail
    for file in schema catalogue population; do
      ${pkgs.podman}/bin/podman exec openfloat cat "database/$file.sql"
    done | ${pkgs.podman}/bin/podman exec -i openfloat-postgres \
      psql -X -q -v ON_ERROR_STOP=1 -U openfloat -d openfloat --single-transaction
    echo "OpenFloat database reseeded"
  '';
  restartUnits = [
    "podman-openfloat-postgres.service"
    "openfloat-postgres-roles.service"
    "podman-openfloat.service"
  ];
in
{
  options.vps.openfloat = {
    enable = lib.mkEnableOption "OpenFloat demo deployment";
    domain = lib.mkOption {
      type = lib.types.str;
      default = "openfloat.rocks";
    };
    image = lib.mkOption {
      type = lib.types.str;
      default = "ghcr.io/getopenfloat/openfloat";
      readOnly = true;
      description = "Image repository; the deployment hook tags each verified revision as latest";
    };
  };

  config = lib.mkIf cfg.enable {
    sops.secrets = lib.genAttrs [
      "openfloat_app_key"
      "openfloat_postgres_admin_password"
      "openfloat_db_password"
      "openfloat_mail_password"
      "openfloat_steam_client_secret"
    ] (_: { });

    systemd.tmpfiles.rules = [
      "d /var/lib/openfloat 0750 root root -"
      "d /var/lib/openfloat/postgres 0700 70 70 -"
      # Uploaded profile pictures; the entrypoint hands it to www-data.
      "d /var/lib/openfloat/storage 0750 root root -"
      # File sessions, so signing in survives a redeploy (the container is recreated each time).
      "d /var/lib/openfloat/sessions 0750 root root -"
    ];

    environment.systemPackages = [ reseed ];

    virtualisation.oci-containers.containers.openfloat-postgres = {
      # Same major version as the course database server.
      image = "docker.io/postgres:16-alpine";
      environment = {
        POSTGRES_USER = "openfloat_cluster_admin";
        POSTGRES_DB = "openfloat";
        POSTGRES_PASSWORD_FILE = "/run/secrets/admin_password";
      };
      volumes = [ "/var/lib/openfloat/postgres:/var/lib/postgresql/data" ];
      extraOptions = [
        "--network=podman"
        "--mount=type=bind,source=${config.sops.templates.openfloat-postgres-admin-password.path},target=/run/secrets/admin_password,ro"
        "--mount=type=bind,source=${config.sops.templates.openfloat-postgres-password.path},target=/run/secrets/postgres_password,ro"
        "--health-cmd=pg_isready -h 127.0.0.1 -U openfloat_cluster_admin -d openfloat"
        "--health-interval=5s"
        "--health-timeout=20s"
        "--health-retries=10"
      ];
    };

    virtualisation.oci-containers.containers.openfloat = {
      image = "${cfg.image}:latest";
      environment = {
        APP_NAME = "OpenFloat";
        APP_ENV = "production";
        APP_DEBUG = "false";
        APP_URL = "https://${cfg.domain}";
        LOG_CHANNEL = "stderr";
        LOG_LEVEL = "warning";
        DB_CONNECTION = "pgsql";
        DB_HOST = "openfloat-postgres";
        DB_PORT = "5432";
        DB_SCHEMA = "lbaw2621";
        DB_SEED_SCHEMA = "false";
        DB_DATABASE = "openfloat";
        DB_USERNAME = "openfloat";
        # Laravel's defaults use database tables the course schema lacks.
        SESSION_DRIVER = "file";
        CACHE_STORE = "file";
        QUEUE_CONNECTION = "sync";
        BROADCAST_DRIVER = "log";
        # Mailtrap Email Sending (not the sandbox): the password is the domain's API token.
        MAIL_MAILER = "smtp";
        MAIL_HOST = "live.smtp.mailtrap.io";
        MAIL_PORT = "587";
        MAIL_USERNAME = "api";
        MAIL_FROM_ADDRESS = "hello@${cfg.domain}";
        MAIL_FROM_NAME = "OpenFloat";
      };
      environmentFiles = [ config.sops.templates.openfloat-env.path ];
      volumes = [
        "/var/lib/openfloat/storage:/var/www/storage/app"
        "/var/lib/openfloat/sessions:/var/www/storage/framework/sessions"
      ];
      ports = [ "127.0.0.1:${toString port}:80" ];
      dependsOn = [ "openfloat-postgres" ];
      extraOptions = [ "--network=podman" ];
    };

    systemd.services.openfloat-postgres-roles = {
      description = "Separate OpenFloat PostgreSQL cluster administration";
      requires = [ "podman-openfloat-postgres.service" ];
      after = [ "podman-openfloat-postgres.service" ];
      before = [ "podman-openfloat.service" ];
      requiredBy = [ "podman-openfloat.service" ];
      restartTriggers = [ databaseRoles ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = databaseRoles;
      };
    };
    # The first start pulls the private image with the shared GHCR login.
    systemd.services.podman-openfloat = {
      after = [ "packages-registry-login.service" ];
      wants = [ "packages-registry-login.service" ];
      restartTriggers = [ databaseRoles ];
    };

    sops.templates = {
      "openfloat-postgres-admin-password" = {
        content = config.sops.placeholder.openfloat_postgres_admin_password;
        mode = "0400";
        inherit restartUnits;
      };
      "openfloat-postgres-password" = {
        content = config.sops.placeholder.openfloat_db_password;
        mode = "0400";
        inherit restartUnits;
      };
      "openfloat-env" = {
        content = ''
          APP_KEY=${config.sops.placeholder.openfloat_app_key}
          DB_PASSWORD=${config.sops.placeholder.openfloat_db_password}
          MAIL_PASSWORD=${config.sops.placeholder.openfloat_mail_password}
          STEAM_CLIENT_SECRET=${config.sops.placeholder.openfloat_steam_client_secret}
        '';
        mode = "0400";
        restartUnits = [ "podman-openfloat.service" ];
      };
    };

    vps.caddy.internalPorts.${cfg.domain} = port;
  };
}
