# Caddy reverse proxy for VPS services
# Handles automatic HTTPS and subdomain routing
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.vps.caddy;
  cloudflareIps = import ../../shared/cloudflare-ips.nix;

  # An OpenPost release restarts its container for a few seconds. Hold new
  # requests until it listens again instead of answering 502. Caddy resends
  # only requests it could not deliver, so nothing runs twice.
  inherit (cfg) openpostBackend;
  waitForRestart = ''
    lb_try_duration 30s
    lb_try_interval 250ms
  '';

  # Only forward redirect and verification paths. A rollback to a version
  # without link support must never expose the app under a customer's host.
  linkHeaders = ''
    header_up -Authorization
    header_up -Cookie
    header_down -Set-Cookie
  '';
  linkResponse = ''
    @redirectReply header X-Robots-Tag noindex
    handle_response @redirectReply {
      copy_response
    }
    handle_response {
      respond 404
    }
  '';

  # Shlink forwarded campaign parameters. Preserve those on the two legacy
  # hosts without letting visitors replace destination IDs or referral codes.
  legacyQuery = ''
    header_down Location "^([^?#]+[?][^#]*)(#.*)?$" "$1{extraQuery}$2"
    header_down Location "^([^?#]+)(#.*)?$" "$1{firstQuery}$2"
  '';
  # Shlink also resolved its default slugs on ref.rgo.pt. Try these aliases
  # only on a miss, so an explicit new link on ref.rgo.pt takes precedence.
  legacyAliases = ''
    @missing status 404
    handle_response @missing {
      @alias path /leetcode /kick /komoot /hevy /devto /nostr /linkedin /music /movies /paypal /github /x /mastodon /youtube /appointments /instagram /donate /twitch /threads /bluesky /form-clutch /openpost /turnos /enf /float /about
      route {
        reverse_proxy @alias ${openpostBackend} {
          ${waitForRestart}
          header_up Host url.rgo.pt
          ${linkHeaders}
          ${legacyQuery}
          ${linkResponse}
        }
        respond 404
      }
    }
  '';
  mkLinkProxy =
    {
      legacy ? false,
      aliases ? false,
    }:
    ''
      log_skip
      ${lib.optionalString legacy ''
        header Strict-Transport-Security "max-age=31536000; includeSubDomains; preload"
        header X-Content-Type-Options nosniff
        map {query} {firstQuery} {extraQuery} {
          ~^(?i)((utm_[a-z0-9_]+|fbclid|gclid|msclkid|ttclid|src|source|campaign|amp%3butm_campaign)=[^&$#]*&?)+$ ?$0 &$0
          default "" ""
        }
      ''}
      @link {
        method GET HEAD
        path_regexp ^/([A-Za-z0-9][A-Za-z0-9_-]{0,99}|[.]well-known/openpost-link/[A-Za-z0-9-]+)$
      }
      handle @link {
        reverse_proxy ${openpostBackend} {
          ${waitForRestart}
          ${linkHeaders}
          ${lib.optionalString legacy legacyQuery}
          ${lib.optionalString aliases legacyAliases}
          ${linkResponse}
        }
      }
      handle {
        respond 404
      }
    '';
  linkProxy = mkLinkProxy { };

  staticVirtualHosts = {
    "link.openpo.st".extraConfig = linkProxy;
    # A DNS-only CNAME target. Customer TLS is authorized by the application.
    "links.openpo.st".extraConfig = "respond 404";
    "https://".extraConfig = ''
      tls {
        on_demand
      }
    ''
    + linkProxy;

    # n8n - workflow automation
    "n8n.rgo.pt" = {
      extraConfig = ''
        reverse_proxy localhost:${toString (cfg.internalPorts.n8n or 5678)}

        # Security headers
        header {
          Strict-Transport-Security "max-age=31536000; includeSubDomains; preload"
          X-Content-Type-Options "nosniff"
          X-Frame-Options "DENY"
          X-XSS-Protection "1; mode=block"
          Referrer-Policy "strict-origin-when-cross-origin"
        }
      '';
    };

    # Ghost - blog
    "cs.rgo.pt" = {
      extraConfig = ''
        reverse_proxy localhost:${toString (cfg.internalPorts.ghost or 2368)}

        header {
          Strict-Transport-Security "max-age=31536000; includeSubDomains; preload"
          X-Content-Type-Options "nosniff"
          X-Frame-Options "SAMEORIGIN"
          X-XSS-Protection "1; mode=block"
          Referrer-Policy "strict-origin-when-cross-origin"
        }
      '';
    };

    # Vaultwarden - password manager
    "vault.rgo.pt" = {
      extraConfig = ''
        reverse_proxy localhost:${toString (cfg.internalPorts.vaultwarden or 80)}

        # Vaultwarden-specific settings
        header {
          Strict-Transport-Security "max-age=31536000; includeSubDomains; preload"
          X-Content-Type-Options "nosniff"
          X-Robots-Tag "noindex, nofollow"
        }
      '';
    };

    # Postiz - social media scheduler
    "postiz.rgo.pt" = {
      extraConfig = ''
        reverse_proxy localhost:${toString (cfg.internalPorts.postiz or 5000)}

        header {
          Strict-Transport-Security "max-age=31536000; includeSubDomains; preload"
          X-Content-Type-Options "nosniff"
          X-Frame-Options "SAMEORIGIN"
          X-XSS-Protection "1; mode=block"
          Referrer-Policy "strict-origin-when-cross-origin"
        }
      '';
    };

    # Temporal UI - Postiz workflow monitoring
    "temporal.rgo.pt" = {
      extraConfig = ''
        reverse_proxy localhost:${toString (cfg.internalPorts.postiz-temporal-ui or 8080)}

        header {
          Strict-Transport-Security "max-age=31536000; includeSubDomains; preload"
          X-Content-Type-Options "nosniff"
          X-Frame-Options "SAMEORIGIN"
          X-XSS-Protection "1; mode=block"
          Referrer-Policy "strict-origin-when-cross-origin"
        }
      '';
    };

    # Deploy webhook - GitHub push-to-deploy
    "webhooks.rgo.pt" = {
      extraConfig = ''
        reverse_proxy localhost:${toString (cfg.internalPorts."webhooks.rgo.pt" or 9000)}
      '';
    };

    # OpenPost former app host
    "app.openpost.social" = {
      extraConfig = ''
        redir https://app.openpo.st{uri} permanent
      '';
    };

    # OpenPost canonical app host
    "app.openpo.st" = {
      extraConfig = ''
        reverse_proxy ${openpostBackend} {
          ${waitForRestart}
        }

        header {
          Strict-Transport-Security "max-age=31536000; includeSubDomains; preload"
          X-Content-Type-Options "nosniff"
          X-Frame-Options "SAMEORIGIN"
          X-XSS-Protection "1; mode=block"
          Referrer-Policy "strict-origin-when-cross-origin"
        }
      '';
    };

    # OpenPost upload host. DNS-only, so it bypasses Cloudflare's request-body
    # limit; it serves only the ticket-authenticated MCP upload endpoint.
    "upload.openpo.st" = {
      extraConfig = ''
        @upload {
          method PUT OPTIONS
          path /mcp/media-upload
        }
        handle @upload {
          reverse_proxy ${openpostBackend} {
            ${waitForRestart}
          }
        }
        handle {
          respond 404
        }
      '';
    };

    # Redirect old domain to app
    "openpost.rgo.pt" = {
      extraConfig = ''
        redir https://app.openpo.st{uri} permanent
      '';
    };

    # TRNDb CMS
    "trndb.rgo.pt" = {
      extraConfig = ''
        reverse_proxy localhost:${toString (cfg.internalPorts.trndb or 8056)}

        header {
          Strict-Transport-Security "max-age=31536000; includeSubDomains; preload"
          X-Content-Type-Options "nosniff"
          X-Frame-Options "SAMEORIGIN"
          X-XSS-Protection "1; mode=block"
        }
      '';
    };

    "url.rgo.pt".extraConfig = mkLinkProxy { legacy = true; };
    "ref.rgo.pt".extraConfig = mkLinkProxy {
      legacy = true;
      aliases = true;
    };

    # Shlink Web Client - admin UI
    "shlink-admin.rgo.pt" = {
      extraConfig = ''
        reverse_proxy localhost:${toString (cfg.internalPorts."shlink-admin.rgo.pt" or 8088)}

        header {
          Strict-Transport-Security "max-age=31536000; includeSubDomains; preload"
          X-Content-Type-Options "nosniff"
          X-Frame-Options "SAMEORIGIN"
          X-XSS-Protection "1; mode=block"
          Referrer-Policy "strict-origin-when-cross-origin"
        }
      '';
    };
  }
  // lib.optionalAttrs config.vps.umami.enable {
    # Umami - analytics
    "cool.rgo.pt" = {
      extraConfig = ''
        reverse_proxy localhost:${toString (cfg.internalPorts.umami or 3000)} {
          # GHSA-3xx8-742v-m4mq: tracking JWTs are accepted as share tokens.
          # Disable share-link authorization at the public boundary until
          # upstream distinguishes these tokens. Normal login and collection
          # remain available.
          header_up -X-Umami-Share-Token
          header_up -X-Umami-Share-Context
        }

        header {
          Strict-Transport-Security "max-age=31536000; includeSubDomains; preload"
          X-Content-Type-Options "nosniff"
          X-Frame-Options "SAMEORIGIN"
          X-XSS-Protection "1; mode=block"
          Referrer-Policy "strict-origin-when-cross-origin"
        }
      '';
    };
  };

  # A disabled service must not leave a proxy to a reusable loopback port.
  # Registration is owned by each enabled service, including custom domains.
  staticUpstreams = {
    "n8n.rgo.pt" = "n8n";
    "cs.rgo.pt" = "ghost";
    "vault.rgo.pt" = "vaultwarden";
    "postiz.rgo.pt" = "postiz";
    "temporal.rgo.pt" = "postiz-temporal-ui";
    "webhooks.rgo.pt" = "webhooks.rgo.pt";
    "app.openpo.st" = "openpost";
    "upload.openpo.st" = "openpost";
    "link.openpo.st" = "openpost";
    "links.openpo.st" = "openpost";
    "https://" = "openpost";
    "trndb.rgo.pt" = "trndb";
    "url.rgo.pt" = "openpost";
    "ref.rgo.pt" = "openpost";
    "shlink-admin.rgo.pt" = "shlink-admin.rgo.pt";
  };
  activeStaticVirtualHosts = lib.filterAttrs (
    domain: _:
    !(builtins.hasAttr domain staticUpstreams)
    || builtins.hasAttr staticUpstreams.${domain} cfg.internalPorts
  ) staticVirtualHosts;

  dynamicVirtualHosts =
    lib.mapAttrs'
      (
        domain: port:
        lib.nameValuePair domain {
          extraConfig = ''
            reverse_proxy localhost:${toString port}
          '';
        }
      )
      (
        lib.filterAttrs (
          name: _: (builtins.match ".*\\..*" name) != null && !(builtins.hasAttr name staticVirtualHosts)
        ) cfg.internalPorts
      );

  # Keep per-site logs bounded. With 19 generated hosts, a 6 MiB active file
  # plus one retained roll caps aggregate access logs near 228 MiB.
  mkAccessLog =
    domain:
    let
      logName = builtins.replaceStrings [ "/" "*" ":" ] [ "_" "_" "_" ] domain;
    in
    ''
      output file /var/log/caddy/access-${logName}.log {
        roll_size 6MiB
        roll_keep 1
        roll_keep_for 168h
      }
      format json
    '';

  withAccessLog = domain: virtualHost: virtualHost // { logFormat = cfg.accessLogFor domain; };

  # A host proxied through Cloudflare accepts connections only from its edge
  # (and loopback for local checks), so the origin cannot be used to bypass
  # Cloudflare's protections or spoof forwarded client addresses.
  withOriginLock =
    domain: virtualHost:
    if builtins.elem domain cfg.cloudflareOnlyHosts then
      virtualHost
      // {
        extraConfig = ''
          @notCloudflare not remote_ip ${lib.concatStringsSep " " cloudflareIps} 127.0.0.0/8 ::1
          abort @notCloudflare
        ''
        + virtualHost.extraConfig;
      }
    else
      virtualHost;
in
{
  options.vps.caddy = {
    enable = lib.mkEnableOption "Enable Caddy";

    internalPorts = lib.mkOption {
      type = lib.types.attrsOf lib.types.int;
      default = { };
      description = "Map of service names to internal ports";
    };

    openpostBackend = lib.mkOption {
      type = lib.types.str;
      default = "127.0.0.1:8090";
      description = "Address where Caddy reaches the OpenPost web container.";
    };

    cloudflareOnlyHosts = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Hosts proxied through Cloudflare that refuse connections from anywhere but its edge. Enable a host only after its DNS record is proxied.";
    };

    accessLogFor = lib.mkOption {
      type = lib.types.functionTo lib.types.lines;
      default = mkAccessLog;
      internal = true;
      description = "Build the shared bounded access-log policy for a Caddy virtual host";
    };
  };

  config = lib.mkIf cfg.enable {
    services.caddy = {
      enable = true;
      # GHSA-8qx7-j2v2-x6q5 affects both locked package sets at 2.11.4.
      package = pkgs.callPackage ./_package.nix { };

      # Requests through Cloudflare's proxy arrive from its edge. Trust its
      # forwarded client address only from those ranges, read right to left,
      # so direct visitors cannot spoof X-Forwarded-For.
      globalConfig = ''
        ${lib.optionalString (cfg.internalPorts ? openpost) ''
          on_demand_tls {
            ask http://127.0.0.1:${toString cfg.internalPorts.openpost}/api/v1/internal/link-certificate
          }
        ''}
        servers {
          trusted_proxies static ${lib.concatStringsSep " " cloudflareIps}
          trusted_proxies_strict
          client_ip_headers CF-Connecting-IP X-Forwarded-For
        }
      '';

      virtualHosts = lib.mapAttrs (
        domain: virtualHost: withAccessLog domain (withOriginLock domain virtualHost)
      ) (activeStaticVirtualHosts // dynamicVirtualHosts);
    };
  };
}
