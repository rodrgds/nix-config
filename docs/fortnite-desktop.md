# Play Fortnite on rgo-desktop

Run `rebuild` on the desktop to install the Epic Games Launcher and a separate
`NixOS EAC` firmware boot entry. The default configuration uses Bazzite's signed
kernel and matching signed NVIDIA modules for the RTX 2070. It still runs NixOS.
This keeps subsequent rebuilds on the same driver stack as the gaming boot entry.
Nix creates the conventional service and helper directories EAC's installer needs;
`core.nix` provides `nix-ld` for its unmodified Linux binaries.

The desktop enables `apps.epic-games.disableNvRawAccessChains` for the NVIDIA
Performance-mode GPU hang reported in [NVIDIA issue 1628](https://github.com/NVIDIA/open-gpu-kernel-modules/issues/1628).
It sets `VKD3D_DISABLE_EXTENSIONS=VK_NV_raw_access_chains` inside the Epic launcher
runtime, affecting games launched through it. This is a workaround to test,
not a confirmed fix on this machine. It does not impose a frame-rate limit.
After rebuilding, fully quit and reopen Epic before retrying the same freebuild.
Disable the option to remove the workaround.

The EAC boot checks and service installation passed on this desktop. The user
confirmed gameplay works with the NVIDIA workaround; long-session stability
still needs observation.

## Update the launcher

Epic owns launcher updates. Nix supplies the shortcut and AppImage runtime with
GnuTLS for Proton. First activation or first launch downloads the official
AppImage over HTTPS to
`~/.local/share/epic-games-launcher/EpicGamesLauncher.AppImage`. Later rebuilds
preserve that file, including updates installed by Epic.

The runtime exports the writable `APPIMAGE` path so Epic can detect its install
format and replace it. The launcher wrapper puts `TMPDIR` beside the AppImage
because Epic installs updates with an atomic rename that fails across mounts.
The binfmt runtime also includes GnuTLS so Epic's own restart can run games.
Use the application menu or `epic-games-launcher` to retain the NVIDIA workaround.

The native updater completed a 0.128.0 to 0.129.0 update and restarted successfully
on this desktop on December 5, 2026. A rebuild is needed once to migrate the menu
entry; subsequent Epic launcher updates do not need a rebuild.

## Enroll the gaming certificate

1. After a successful rebuild, keep Secure Boot disabled for the first enrollment.
   Run:

   ```sh
   sudo eacnix-enroll-mok
   sudo eac-reboot
   ```

   Choose a temporary enrollment password when prompted. The second command reboots.
2. In the blue MokManager screen, choose **Enroll MOK**, confirm the Universal Blue
   certificate, and enter that password. Complete enrollment and reboot.
3. Enter the firmware settings. Enable TPM 2.0, AMD IOMMU, and Secure Boot with
   verification enforced. Keep Microsoft's UEFI certificates enrolled, since the
   signed bootloader needs them. Enable pre-boot DMA protection if available.
4. Select **NixOS EAC** in the firmware boot menu. The normal NixOS entry uses
   unsigned systemd-boot and cannot boot with Secure Boot enabled. To keep gaming
   with Secure Boot on, select NixOS EAC as the firmware default. To return to
   the original entry, disable Secure Boot again.

`eac-reboot` selects the gaming entry for one boot only. It does not change the
firmware default. Do not select the old unsigned entry with Secure Boot enabled.

## Check the system and install Fortnite

After booting **NixOS EAC**, run:

```sh
sudo eacnix-check
nvidia-smi
```

Resolve failed or unknown security checks before trying Fortnite. Confirm that
`nvidia-smi` sees the RTX 2070 and the matching NVIDIA driver.

Open **Epic Games Launcher** from the application menu, sign in, and install
Fortnite. Follow the launcher's compatibility-layer and anti-cheat installation
prompts. Verify that a match starts and stays running. Passing `eacnix-check`
alone does not prove that Epic accepts the boot setup.

## Sources

- [eacnix setup and limitations](https://github.com/samos667/eacnix), pinned in
  `flake.lock`. Its Bazzite NVIDIA path has limited hardware testing.
- [Epic's Linux security requirements](https://onlineservices.epicgames.com/news/introducing-easy-anti-cheat-linux-v2).
- [Fortnite Linux beta announcement](https://onlineservices.epicgames.com/news/eac-linux-v2-brings-fortnite-to-linux-in-beta).
