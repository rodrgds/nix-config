{
  lib,
  config,
  pkgs,
  username,
  constants,
  ...
}:
let
  cfg = config.apps.vesktop;
  inherit (constants) isDarwin isLinux;
  vesktopSettings = {
    splashBackground = constants.colors.bg0;
    splashColor = constants.colors.fg0;
    splashTheming = true;
  };
  flexokiTheme = ''
    /**
     * @name Flexoki Dark
     * @author Rodrigo Dias
     * @description Flexoki's warm ink palette for Vesktop and Vencord.
     * @version 1.0.0
     */

    @import url("https://mwittrien.github.io/BetterDiscordAddons/Themes/DiscordRecolor/DiscordRecolor.css");

    :root {
      --accentcolor: 36, 131, 123;
      --accentcolor2: 206, 93, 151;
      --linkcolor: 58, 169, 159;
      --mentioncolor: 208, 162, 21;
      --successcolor: 135, 154, 57;
      --warningcolor: 208, 162, 21;
      --dangercolor: 209, 77, 65;

      --textbrightest: 218, 216, 206;
      --textbrighter: 206, 205, 195;
      --textbright: 183, 181, 172;
      --textdark: 135, 133, 128;
      --textdarker: 111, 110, 105;
      --textdarkest: 87, 86, 83;

      --backgroundcode: 40, 39, 38;
      --backgroundaccent: 64, 62, 60;
      --backgroundprimary: 16, 15, 15;
      --backgroundsecondary: 28, 27, 26;
      --backgroundsecondaryalt: 28, 27, 26;
      --backgroundtertiary: 16, 15, 15;
      --backgroundfloating: 28, 27, 26;
      --framecolor: 64, 62, 60, 0.55;

      --font: "${constants.fonts.ui}", sans-serif;
      --settingsicons: 0;
    }

    ::selection {
      color: #fffcf0;
      background: #24837b;
    }

    :focus-visible {
      outline-color: #da702c;
    }

    code,
    pre {
      font-family: "${constants.fonts.mono}", monospace !important;
    }
  '';
in
{
  options.apps.vesktop = {
    enable = lib.mkEnableOption "Enable Vesktop";
  };

  config = lib.mkIf cfg.enable (
    lib.mkMerge [
      (lib.optionalAttrs isLinux {
        environment.systemPackages = [ pkgs.vesktop ];
      })
      (lib.optionalAttrs isDarwin {
        homebrew.casks = [ "vesktop" ];
      })
      {
        home-manager.users.${username} = hm: {
          # Vesktop rewrites its own settings.json, replacing a Home Manager
          # link with a regular file and failing the next activation's backup.
          # Merge the declared keys into the app-owned file instead.
          home.activation.vesktopSettings = hm.lib.hm.dag.entryAfter [ "writeBoundary" ] ''
            settings="${
              if isDarwin then "$HOME/Library/Application Support" else "$HOME/.config"
            }/vesktop/settings.json"
            mkdir -p "$(dirname "$settings")"
            merged=$(mktemp "$settings.XXXXXX")
            chmod 644 "$merged"
            if [ -f "$settings" ]; then cat "$settings"; else echo '{}'; fi \
              | ${pkgs.jq}/bin/jq --argjson declared ${lib.escapeShellArg (builtins.toJSON vesktopSettings)} \
                '. + $declared' > "$merged"
            run mv -f "$merged" "$settings"
          '';

          programs.vesktop = {
            enable = true;
            package = null;
            vencord = {
              themes.flexoki = flexokiTheme;
              settings = {
                enabledThemes = [ "flexoki.css" ];
                themeLinks = [ ];
                useQuickCss = false;
              };
            };
          };
        };
      }
    ]
  );
}
