{
  lib,
  config,
  constants,
  pkgs,
  username,
  ...
}:
let
  cfg = config.apps.claude;
  toolchain = config.apps.javascript-toolchain;
  claudeBin = "${toolchain.npm.binDir}/claude";
  executorConfig =
    name: url:
    pkgs.writeText name (
      builtins.toJSON {
        mcpServers.executor = {
          type = "http";
          inherit url;
        };
      }
    );
  managedConfig = executorConfig "claude-code-config.json" "https://executor.sh/rodrigo-dias/mcp";
  # Each CLAUDE_CONFIG_DIR profile, then its managed config.
  profileArguments = lib.concatStringsSep " " (
    lib.mapAttrsToList (
      folder: url:
      "${lib.escapeShellArg "${constants.homeDir}/${folder}"} ${executorConfig "claude-code-profile-config.json" url}"
    ) cfg.profiles
  );
  # Attribution lands in commit trailers, PR bodies and session links. Empty
  # strings disable the first two; sessionUrl disables the trailer line.
  managedSettings = pkgs.writeText "claude-code-settings.json" (
    builtins.toJSON {
      attribution = {
        commit = "";
        pr = "";
        sessionUrl = false;
      };
    }
  );
  configure = pkgs.writeShellApplication {
    name = "configure-claude-code";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.diffutils
      pkgs.jq
    ];
    text = builtins.readFile ./configure.sh;
  };
in
{
  options.apps.claude = {
    enable = lib.mkEnableOption "Enable Claude";
    profiles = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = { };
      example = {
        ".claudeWork" = "https://mcp.executor.sh/mcp";
      };
      description = ''
        CLAUDE_CONFIG_DIR folders under home, each with its Executor MCP
        address. Each gets Executor, the managed settings and the shared
        skills; the Executor account is chosen when signing in from it.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    apps.agents.enable = true;
    apps.javascript-toolchain = {
      enable = true;
      npm.cliPackages.claude = {
        package = "@anthropic-ai/claude-code@latest";
        allowScripts = [ "@anthropic-ai/claude-code" ];
        bootstrapChecks = [
          "${lib.escapeShellArg claudeBin} --version >/dev/null 2>&1"
        ];
        # claude-code ships its platform binary as an optional dependency and
        # its postinstall exits 0 with a broken stub if that download is dropped
        # (e.g. sleep mid-update). Verify the binary runs and retry once.
        postUpdate = [
          ''
            if ! ${lib.escapeShellArg claudeBin} --version >/dev/null 2>&1; then
              npm install \
                --global \
                --prefix "$install_root" \
                --no-audit \
                --no-fund \
                --allow-scripts=@anthropic-ai/claude-code \
                @anthropic-ai/claude-code@latest
              ${lib.escapeShellArg claudeBin} --version >/dev/null
            fi
          ''
        ];
      };
    };

    home-manager.users.${username} = { lib, ... }: {
      home.activation.configureClaudeCode =
        lib.hm.dag.entryAfter
          [
            "writeBoundary"
            "linkSkills"
          ]
          ''
            ${configure}/bin/configure-claude-code \
              "$HOME" \
              ${lib.escapeShellArg "${constants.homeDir}/.agents/skills"} \
              ${managedConfig} \
              ${managedSettings} \
              ${profileArguments}
          '';
    };
  };
}
