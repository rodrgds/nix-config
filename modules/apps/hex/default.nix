{
  config,
  constants,
  lib,
  pkgs,
  username,
  ...
}:
let
  # On Linux the Hyprland module owns Hex and its compositor shortcut.
  hex = "/Applications/Hex.app/Contents/MacOS/hex";
  shortcuts = {
    dictation_hotkey = "control+space";
    shortcut_mode = "toggle";
  };
  initialSettings = shortcuts // {
    "transcription.model" = "parakeet_v3";
    "transcription.language" = "auto";
  };
in
{
  options.apps.hex.enable = lib.mkEnableOption "Hex dictation on macOS";

  config = lib.optionalAttrs constants.isDarwin (
    lib.mkIf config.apps.hex.enable {
      homebrew.taps = [
        {
          name = "anomalyco/tap";
          trusted = true;
        }
      ];
      homebrew.casks = [ "anomalyco/tap/hex" ];

      home-manager.users.${username} =
        { lib, ... }:
        {
          home.activation.hexDictation = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
            if [ -z "''${DRY_RUN:-}" ] && [ -x ${hex} ]; then
              # Release only the default previous-input-source binding. Keep
              # custom bindings and Ctrl+Shift+Space for the next input source.
              if binding="$(/usr/bin/defaults export com.apple.symbolichotkeys - |
                /usr/bin/plutil -extract AppleSymbolicHotKeys.60 json -o - - 2>/dev/null |
                ${pkgs.jq}/bin/jq -e 'select(.enabled and .value.parameters == [32,49,262144]) | .enabled = false' |
                /usr/bin/plutil -convert xml1 -o - - 2>/dev/null)"; then
                /usr/bin/defaults write com.apple.symbolichotkeys AppleSymbolicHotKeys -dict-add 60 "$binding"
                /System/Library/PrivateFrameworks/SystemAdministration.framework/Resources/activateSettings -u
              fi

              # Set the multilingual model before first launch. Later model
              # changes belong to the user. Hex owns its native login item.
              if [ -f "$HOME/Library/Application Support/hex/settings.json" ]; then
                ${hex} settings apply - <<< ${lib.escapeShellArg (builtins.toJSON shortcuts)}
              else
                ${hex} settings apply - <<< ${lib.escapeShellArg (builtins.toJSON initialSettings)}
              fi
              ${hex} start
              ${hex} launch-at-login on || echo "Enable Launch at Login in Hex after setup." >&2
            fi
          '';
        };
    }
  );
}
