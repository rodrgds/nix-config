# EasyEffects voice processing (Linux only; EasyEffects has no macOS build).
# Adds an "Easy Effects Source" microphone with the clean-voice chain. The
# hardware mic stays untouched: apps are not moved automatically, so pick
# "Easy Effects Source" in OBS, Discord, etc. where processed audio is wanted.
{
  lib,
  config,
  pkgs,
  username,
  ...
}:
let
  cfg = config.apps.easyeffects;
  presetName = "clean-voice";
in
{
  options.apps.easyeffects = {
    enable = lib.mkEnableOption "EasyEffects microphone processing";
  };

  config = lib.mkIf cfg.enable {
    home-manager.users.${username} = hm: {
      services.easyeffects = {
        enable = true;
        extraPresets.${presetName}.input = {
          blocklist = [ ];
          plugins_order = [
            "filter#0"
            "speex#0"
            "limiter#0"
          ];
          # Keep the voice natural: fixed gain for the quiet QuadCast and a
          # high-pass for rumble and stand bumps. RNNoise (gated pauses to
          # dead silence), compression and auto gain all sounded artificial;
          # final loudness belongs in the edit.
          "filter#0" = {
            bypass = false;
            input-gain = 17.0;
            type = "High-pass";
            mode = "RLC (BT)";
            slope = "x2";
            frequency = 80.0;
          };
          # Mild Speex denoise (the OBS setting that sounded natural): lowers
          # fan/room noise about 10 dB and keeps some room tone in pauses.
          "speex#0" = {
            bypass = false;
            enable-denoise = true;
            noise-suppression = -30;
            enable-agc = false;
            enable-dereverb = false;
            vad.enable = false;
          };
          # Catches only occasional peaks. Gain boost is on by default and
          # would push the ceiling back to 0 dBFS.
          "limiter#0" = {
            bypass = false;
            mode = "Herm Thin";
            threshold = -1.0;
            gain-boost = false;
            lookahead = 2.0;
            attack = 2.0;
            release = 10.0;
          };
        };
      };

      # EasyEffects 8.2 ignores --load-preset on the first instance, so load
      # the preset through the running service once its source exists.
      # Restart on rebuild when the preset changes, so the new one is loaded.
      systemd.user.services.easyeffects.Unit.X-Restart-Triggers = [
        hm.config.xdg.dataFile."easyeffects/input/${presetName}.json".source
      ];
      systemd.user.services.easyeffects.Service.ExecStartPost =
        "${pkgs.writeShellScript "easyeffects-load-preset" ''
          for _ in $(seq 60); do
            if ${pkgs.pipewire}/bin/pw-cli ls Node | grep -q 'node.name = "easyeffects_source"'; then
              exec ${hm.config.services.easyeffects.package}/bin/easyeffects --load-preset ${presetName}
            fi
            sleep 0.5
          done
          echo "easyeffects_source did not appear" >&2
          exit 1
        ''}";

      # EasyEffects moves every stream through itself by default. Keep the
      # hardware devices usable directly; the file stays writable for the app.
      # Its inactivity timer unlinks the chain when no app records, and never
      # relinks it while Easy Effects Source is the default mic (silent
      # source), so keep the chain linked.
      home.activation.easyeffectsSettings = hm.lib.hm.dag.entryAfter [ "writeBoundary" ] ''
        for key in processAllInputs processAllOutputs inactivityTimerEnable; do
          run ${pkgs.kdePackages.kconfig}/bin/kwriteconfig6 \
            --file "''${XDG_CONFIG_HOME:-$HOME/.config}/easyeffects/db/easyeffectsrc" \
            --group EffectsPipelines --key "$key" --type bool false
        done
      '';
    };
  };
}
