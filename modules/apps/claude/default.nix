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
    name: servers:
    pkgs.writeText name (
      builtins.toJSON {
        mcpServers = lib.mapAttrs (_: url: {
          type = "http";
          inherit url;
        }) servers;
      }
    );
  normalizeProfileServers =
    servers: if builtins.isString servers then { executor = servers; } else servers;
  managedConfig = executorConfig "claude-code-config.json" {
    executor = "https://executor.sh/rodrigo-dias/mcp";
  };
  # Each CLAUDE_CONFIG_DIR profile, then its managed config.
  profileArguments = lib.concatStringsSep " " (
    lib.mapAttrsToList (
      folder: servers:
      "${lib.escapeShellArg "${constants.homeDir}/${folder}"} ${executorConfig "claude-code-profile-config.json" (normalizeProfileServers servers)}"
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
      type = lib.types.attrsOf (lib.types.either lib.types.str (lib.types.attrsOf lib.types.str));
      default = { };
      example = {
        ".claudeWork" = "https://mcp.executor.sh/mcp";
        ".claudePersonal" = {
          executor-personal = "https://mcp.executor.sh/mcp";
          executor-work = "https://mcp.executor.sh/mcp";
        };
      };
      description = ''
        CLAUDE_CONFIG_DIR folders under home, each mapped to either a single
        Executor MCP address (registered as `executor`) or an attribute set of
        MCP server names to HTTP URLs. Each gets its managed MCP servers, the
        managed settings, the shared global instructions, and the shared skills;
        the Executor account for each server is chosen when signing in from that
        profile.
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

    home-manager.users.${username} =
      { lib, ... }:
      {
        home.file = lib.mkMerge (
          map (folder: {
            "${folder}/CLAUDE.md".source = ../agents/AGENTS.md;
            "${folder}/AGENTS.md".source = ../agents/AGENTS.md;
          }) (builtins.attrNames cfg.profiles)
        );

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
