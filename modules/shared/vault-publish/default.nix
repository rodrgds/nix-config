# VPS side of vault publishing: a restricted SSH receiver for snapshots pushed
# by rgo-nas, and the unit that validates them and swaps the live copy the
# personal site reads. The NAS side is documented in README.md.
{
  config,
  constants,
  lib,
  pkgs,
  ...
}:
let
  site = config.vps.hosting.sites.personal;
  root = "/var/lib/personal-site-content";
  incoming = "${root}/incoming";
  # incoming is its own size-capped filesystem, so a stolen NAS key can fill
  # this image but not the root disk. The receiver accepts at most 1 GiB per
  # snapshot; the rest is room for rsync's temporary file and ext4 metadata.
  incomingImage = "/var/lib/personal-site-content-incoming.img";
  incomingSize = "1536M";
  nasKey = constants.sshPublicKeys.vault-publish-nas;
  # Until the NAS key is generated and recorded, nothing can log in.
  nasKeyIsSet = !(lib.hasInfix "PLACEHOLDER" nasKey);
  receive = lib.escapeShellArgs [
    "${pkgs.python3}/bin/python3"
    "-I"
    "${./receiver.py}"
    "--root"
    root
    "--refresh-url"
    "http://127.0.0.1:${toString config.vps.caddy.internalPorts.personal}/api/refresh"
    "--refresh-secret-file"
    config.sops.secrets.website_refresh_secret.path
  ];
in
{
  config = lib.mkIf site.enable {
    # rrsync -wo confines the key to writing under incoming/: it cannot read
    # anything back, run commands or forward ports, and -munge keeps
    # rsync from following a symlink it was sent. The home is root-owned
    # /var/empty, outside the writable tree, so the key cannot plant
    # authorized_keys or a .bashrc that the forced command's shell would
    # source. The receiver treats everything in incoming/ as untrusted.
    users.users.site-content = {
      isSystemUser = true;
      group = "site-content";
      home = "/var/empty";
      createHome = false;
      useDefaultShell = true;
      openssh.authorizedKeys.keys = lib.optional nasKeyIsSet "restrict,command=\"${pkgs.rrsync}/bin/rrsync -wo -munge ${incoming}\" ${nasKey}";
    };
    users.groups.site-content = { };

    # Accepted snapshots are root-owned and world-readable (it is published
    # content), so the site's dynamic user reads them and nothing else writes.
    # No rule for incoming/: tmpfiles would re-own the mounted filesystem.
    # systemd creates the mount point root-owned, so if the capped filesystem
    # is not mounted site-content cannot write to the root disk.
    systemd.tmpfiles.rules = [
      "d ${root} 0755 root root -"
      "d ${root}/snapshots 0755 root root -"
    ];

    systemd.services.personal-site-content-incoming-image = {
      description = "Create the size-capped filesystem for vault snapshot uploads";
      unitConfig = {
        DefaultDependencies = false;
        ConditionPathExists = "!${incomingImage}";
        RequiresMountsFor = [ "/var/lib" ];
      };
      serviceConfig.Type = "oneshot";
      path = [
        pkgs.e2fsprogs
        pkgs.util-linux
      ];
      script = ''
        rm -f ${incomingImage}.tmp
        fallocate -l ${incomingSize} ${incomingImage}.tmp
        mkfs.ext4 -q -m 0 -N 16384 -L site-content ${incomingImage}.tmp
        mv ${incomingImage}.tmp ${incomingImage}
      '';
    };

    fileSystems.${incoming} = {
      device = incomingImage;
      fsType = "ext4";
      noCheck = true;
      options = [
        "loop"
        "nodev"
        "nosuid"
        "noexec"
        "nofail"
        "x-systemd.requires=personal-site-content-incoming-image.service"
        # libmount applies these to the mounted filesystem's root.
        "X-mount.owner=site-content"
        "X-mount.group=site-content"
        "X-mount.mode=0700"
      ];
    };

    systemd.services.personal-site-content = {
      description = "Accept a vault content snapshot from rgo-nas";
      unitConfig = {
        OnFailure = [ "nas-backup-alert@%n.service" ];
        RequiresMountsFor = [ incoming ];
      };
      serviceConfig = {
        Type = "oneshot";
        ExecStart = receive;
        # Exit 3: the snapshot went live but the site refresh failed.
        NoNewPrivileges = true;
        PrivateTmp = true;
        PrivateDevices = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        ReadWritePaths = [ root ];
        RestrictAddressFamilies = [
          "AF_UNIX"
          "AF_INET"
          "AF_INET6"
        ];
        IPAddressAllow = "localhost";
        IPAddressDeny = "any";
        # Root only needs to read the site-content-owned incoming tree.
        CapabilityBoundingSet = [ "CAP_DAC_READ_SEARCH" ];
        MemoryMax = "256M";
        TasksMax = 8;
        TimeoutStartSec = "10min";
        Nice = 10;
      };
    };

    # rsync renames the manifest into place after the tree; that starts the
    # receiver. The timer catches a missed event; unchanged input is a no-op.
    systemd.paths.personal-site-content = {
      wantedBy = [ "paths.target" ];
      pathConfig.PathChanged = "${incoming}/manifest.json";
    };
    systemd.timers.personal-site-content = {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnBootSec = "5min";
        OnUnitActiveSec = "30min";
      };
    };
  };
}
