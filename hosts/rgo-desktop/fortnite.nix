{ inputs, ... }:

{
  imports = [ inputs.eacnix.nixosModules.default ];

  nixpkgs.config.nvidia.acceptLicense = true;

  # Fortnite Performance mode hangs in Niagara compute on this NVIDIA stack.
  # https://github.com/NVIDIA/open-gpu-kernel-modules/issues/1628
  apps.epic-games.disableNvRawAccessChains = true;

  # EAC checks the boot command line as well as the runtime sysctl value.
  boot.kernelParams = [ "sysctl.kernel.kexec_load_disabled=1" ];

  # EAC's native installer writes vendor units and its helper outside the store.
  systemd.tmpfiles.rules = [
    "d /usr/lib/systemd/system 0755 root root -"
    "d /usr/local/bin 0755 root root -"
  ];

  # Keep the signed kernel and NVIDIA stack in the default configuration too,
  # so a normal rebuild cannot switch userspace to a mismatched NVIDIA version.
  # With firmware Secure Boot enabled, enroll the Universal Blue MOK using
  # eacnix-enroll-mok, then confirm enrollment in MokManager after eac-reboot.
  eacnix = {
    enable = true;
    vendor = "bazzite";
    mode = "system";
    nvidia = {
      enable = true;
      flavor = "open";
    };
    boot.addToBootOrder = true;
  };
}
