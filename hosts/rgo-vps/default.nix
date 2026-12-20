{
  constants,
  lib,
  inputs,
  username,
  pkgs,
  ...
}:
let
  rootDisk = import ./root-disk.nix;
  cloudflareIps = import ../../modules/shared/cloudflare-ips.nix;
  tailscaleIPv4 = "100.69.139.47";
in
{
  imports = [
    ./hardware-configuration.nix
    ./disko.nix
    ../../modules/shared/nas-backup
    ../../modules/shared/vault-publish
    ../../modules/shared/radar
  ];

  networking.hostName = "rgo-vps";

  networking.nameservers = [
    "9.9.9.9"
    "149.112.112.112"
    "1.1.1.1"
    "1.0.0.1"
  ];

  core.nix.enable = true;
  core.users.enable = true;
  core.locale.enable = true;
  core.security.enable = true;
  core.system.enable = true;
  core.networking.enable = true;
  core.networking.tailscale.acceptDns = false;

  # Workstation console autologin must never grant the server's passwordless
  # sudo account to a virtual or serial console session.
  services.getty.autologinUser = lib.mkForce null;

  # Deploys flow through the webhook and deploy-rs (rebuild --vps); the
  # generic root-run auto-upgrade poll of main would race that pipeline and
  # re-apply config out of band. Keep the core default disabled here.
  system.autoUpgrade.enable = lib.mkForce false;

  # Keep GC out of the 00:00/04:00 maintenance windows.
  nix.gc.dates = lib.mkForce "*-*-* 05:30:00";

  apps.nix-tools.enable = true;
  environment.systemPackages = [ pkgs.git ];

  core.audio.enable = lib.mkForce false;
  core.xserver.enable = lib.mkForce false;
  core.fonts.enable = lib.mkForce false;
  core.peripherals.enable = lib.mkForce false;
  core.printing.enable = lib.mkForce false;

  secrets.enable = true;
  secrets.isVps = true;

  vps.enableAll = false;
  vps.caddy.enable = true;
  # Proxied through Cloudflare since 2026-12-10; refuse direct connections so
  # the edge's WAF and limits cannot be bypassed.
  vps.caddy.cloudflareOnlyHosts = [
    "app.openpo.st"
    "link.openpo.st"
  ];
  services.podman.enable = true;

  vps.adguardhome = {
    enable = true;
    dnsBindHosts = [
      "127.0.0.1"
      tailscaleIPv4
    ];
  };

  # In Tailscale DNS, this IP is the nameserver restricted to cms.rgo.pt.
  # Clients must accept Tailscale DNS; unrelated domains retain their resolvers.
  # Keep public DNS on the public VPS address for Caddy's ACME challenges.
  services.adguardhome.settings.filtering.rewrites = [
    {
      domain = "cms.rgo.pt";
      answer = tailscaleIPv4;
      enabled = true;
    }
  ];

  # OpenPost uses PostHog, but Montra still depends on the shared Umami service.
  vps.umami.enable = true;
  vps.vaultwarden.enable = true;
  vps.teamspeak.enable = true;
  # Both link hosts now use OpenPost. Retain the old data for rollback.
  vps.shlink.enable = false;
  apps.typst.enable = true;
  vps.hosting.sites = {
    hevyParty.enable = true;
    personal = {
      enable = true;
      # Published notes from the 2ndbrain vault (modules/shared/vault-publish).
      contentSource = "vault";
    };
  };
  vps.hosting.deployments.enable = true;
  vps.openpost = {
    enable = true;
    edition = "cloud";
    # The signed deployment hook pulls and verifies an immutable digest, then
    # updates the local latest tag. Never let a service restart pull a mutable
    # tag behind the deployment gate.
    pullPolicy = "never";
    # Seed a clean image store from the exact release currently proven live.
    # Signed webhook releases replace the local latest tag after this bootstrap.
    bootstrapDigest = "sha256:8222198ca641721ef997063e07ea12bed585cdb1b073d71c857956581e7c9a07";
    bootstrapRevision = "b2acff878ea0f3c126df3654f5997165434f07da";
    extraEnvironment = {
      # Caddy reaches the container through the verified Podman bridge gateway.
      # Behind Cloudflare's proxy, Caddy forwards the edge hop as well, so the
      # app resolves the visitor through both trusted layers.
      OPENPOST_TRUSTED_PROXY_CIDRS = lib.concatStringsSep "," ([ "10.88.0.1/32" ] ++ cloudflareIps);
      OPENPOST_LINK_SHARED_HOST = "link.openpo.st";
      OPENPOST_LINK_CNAME = "links.openpo.st";
      OPENPOST_ZERNIO_INSTANCE_PLATFORMS = "tiktok,instagram,facebook,threads,whatsapp,googlebusiness,pinterest,telegram";
      # MCP file-picker uploads go to a DNS-only host so files over
      # Cloudflare's 100 MB request-body limit still reach the server.
      OPENPOST_UPLOAD_URL = "https://upload.openpo.st";
      # Applied only after both web and worker run the review-aware release.
      OPENPOST_CLIENT_REVIEWS_ENABLED = "true";
      OPENPOST_FEEDBACK_ENABLED = "true";
      OPENPOST_FEEDBACK_RECIPIENT = "OpenPost team";
      OPENPOST_DIAGNOSTICS_INGEST_ENABLED = "true";
      OPENPOST_MEME_GENERATOR_ENABLED = "true";
      # Keep the legacy flag until the always-on Video Editor release reaches production.
      OPENPOST_VIDEO_STUDIO_ENABLED = "true";
    };
  };
  vps.montra = {
    enable = true;
    # Seed an empty local image store from the exact images currently verified
    # in production. Later webhook deploys promote only scanned immutable
    # digests and retain these values solely as disaster-recovery bootstrap.
    bootstrapImages = {
      api = {
        digest = "sha256:70733c9e4fbc8abacd544a08a10790ab525db4b381c7cc4c816b08bd739b034e";
        revision = "ad3e6c2b0689466b645ac0fbe22d3d2c3a209cc8";
      };
      web = {
        digest = "sha256:467b86c830b437fbf37684b13b0857ef061f29adefbb596b0f9980ca9e172602";
        revision = "ad3e6c2b0689466b645ac0fbe22d3d2c3a209cc8";
      };
      embedding = {
        digest = "sha256:270e36f83ebb568df9897374e8562b2401aad801a7056f8e78a8dc6f552762e1";
        revision = "8bdd89d5da25228e9dd246dd75d12203edcdfabe";
      };
      detector = {
        digest = "sha256:7cb8849af875af47086d57900494697b73e3e495ab39ff1b3f1bbce0526f4086";
        revision = "25e28eb6eeb9b41ce98e8ed7abc03b89c2b0fe64";
      };
      postgres = {
        digest = "sha256:084ef441551b6cc1c90657d4d1cb06468205971907adb204751191221c71ad7a";
        revision = "27e5541bdd078df48249fdec7781bc4e3fc4e331";
      };
    };
  };
  vps.unprompted = {
    enable = true;
    domain = "unprompted.to";
    apiDomain = "api.unprompted.to";
    # Security release revision and digests approved by CI run 40220747425.
    bootstrapRevision = "d48973bd391ca2d69a8a56004b3db2cbd03364cb";
    bootstrapDigests = {
      api = "sha256:dda0ec53859bb84af741a068f02461f28be97dfdfca0b3723626e39e78f4acab";
      worker = "sha256:248c511338ba4ea6a9b06daf58f4470a4223f3b3a9f0c869e71c03bc39cbdd01";
      web = "sha256:ff11993732da830a12f7806999dd235f102636010b9fc991b32d8dfaba547a74";
      migrate = "sha256:47da54e8424ded7eabea29c69fdc518809cabe0f07df828ba772b93a3b9ca9f9";
    };
  };

  # Course demo for the LBAW teacher; see modules/services/openfloat.
  vps.openfloat.enable = true;

  vps.n8n.enable = false;
  vps.trndb.enable = false;
  vps.termix.enable = false;
  vps.postiz.enable = false;
  vps.ghost.enable = false;
  vps.unieasy.enable = false;
  vps.pocketbase.enable = false;
  vps.immich-public-proxy.enable = false;

  vps.glances = {
    enable = true;
    bindAddress = "100.69.139.47";
  };

  vps.radarFacts = {
    enable = true;
    bindAddress = tailscaleIPv4;
  };

  apps.bash.enable = true;

  boot.loader.grub = {
    enable = lib.mkForce true;
    devices = lib.mkForce [ "/dev/sda" ];
    efiSupport = lib.mkForce false;
  };

  services.openssh.enable = true;
  services.openssh.settings = {
    PermitRootLogin = "no";
    PasswordAuthentication = false;
    KbdInteractiveAuthentication = false;
  };

  networking.firewall.enable = lib.mkForce true;
  networking.firewall.allowedTCPPorts = [
    22
    80
    443
  ];
  networking.firewall.interfaces.tailscale0.allowedTCPPorts = [ ];

  users.users.${username} = {
    isNormalUser = true;
    extraGroups = [ "wheel" ];
    openssh.authorizedKeys.keys = [
      constants.sshPublicKeys.rgo-laptop
      constants.sshPublicKeys.rgo-desktop
      constants.sshPublicKeys.rgo-termix
      constants.sshPublicKeys.hermes-nas
    ];
  };

  security.sudo.wheelNeedsPassword = false;

  # Keep persistent swap as a build-pressure fallback on this ~7.6 GiB RAM host.
  swapDevices = [
    {
      device = "/swapfile";
      size = 2048;
      priority = -2;
    }
  ];

  # Mount root by filesystem UUID instead of the GPT partition label. The Aug
  # 2026 boot failure was caused by partition 3's GPT name (disk-main-root)
  # vanishing while the ext4 filesystem itself stayed intact; the initrd waits
  # for /dev/disk/by-partlabel/disk-main-root and would not boot. A UUID-based
  # mount survives that class of GPT metadata loss. The same UUID is pinned in
  # disko.nix so a disaster-recovery reinstall reproduces it (see root-disk.nix).
  fileSystems."/".device = lib.mkForce "/dev/disk/by-uuid/${rootDisk.uuid}";

  # Root slice memory protection: let systemd-oomd reclaim under pressure
  # instead of the whole VM hanging and being power-cycled.
  systemd.oomd = {
    enable = true;
    enableRootSlice = true;
  };

  services.journald.extraConfig = ''
    SystemMaxUse=200M
    SystemMaxFileSize=64M
    RuntimeMaxUse=64M
  '';

  networking.wireless.enable = lib.mkForce false;
  services.dbus.implementation = "dbus";

  system.stateVersion = "24.11";
}
