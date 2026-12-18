# Antigravity CLI (`agy`) updates itself in ~/.local/bin, so Nix only provides
# the first install, the shared agent instructions, managed MCP servers and the
# T3 Code provider.
# Skills reach ~/.gemini/config/skills through the shared skills CLI
# (`antigravity-cli` agent in modules/apps/agents).
{
  config,
  lib,
  pkgs,
  username,
  constants,
  ...
}:
let
  cfg = config.apps.antigravity;
  inherit (constants) homeDir;
  agy = "${homeDir}/.local/bin/agy";
  mcpConfig = "${homeDir}/.gemini/config/mcp_config.json";
  t3Settings = "${homeDir}/.t3/userdata/settings.json";
  managedMcpConfig = pkgs.writeText "antigravity-mcp-config.json" (
    builtins.toJSON {
      mcpServers = lib.mapAttrs (_: serverUrl: {
        inherit serverUrl;
      }) cfg.mcpServers;
    }
  );
in
{
  options.apps.antigravity = {
    enable = lib.mkEnableOption "Antigravity CLI (agy)";
    mcpServers = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = {
        executor = "https://executor.sh/rodrigo-dias/mcp";
      };
      example = {
        executor-personal = "https://executor.sh/rodrigo-dias/mcp";
        executor-augusta = "https://mcp.executor.sh/mcp";
      };
      description = ''
        Streamable HTTP MCP servers merged into `~/.gemini/config/mcp_config.json`,
        mapping each server name to its URL. Managed entries overwrite their own
        key; unrelated servers and other settings stay intact. Antigravity keys
        OAuth tokens by URL, so separate accounts need distinct URLs.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    home-manager.users.${username} =
      { lib, ... }:
      {
        home.file.".gemini/config/AGENTS.md".source = ../agents/AGENTS.md;

        # Merge rather than symlink so `agy mcp` stays writable and unmanaged
        # servers survive rebuilds. `-s` handles an existing empty file.
        home.activation.antigravityMcpConfig = lib.mkIf (cfg.mcpServers != { }) (
          lib.hm.dag.entryAfter [ "writeBoundary" ] ''
            config=${lib.escapeShellArg mcpConfig}
            mkdir -p "$(dirname "$config")"
            tmp=$(mktemp "$config.XXXXXX")
            if {
              if [ -s "$config" ]; then
                ${lib.getExe pkgs.jq} --slurpfile managed ${managedMcpConfig} \
                  '.mcpServers = ((.mcpServers // {}) + $managed[0].mcpServers)' \
                  "$config" > "$tmp"
              else
                ${lib.getExe pkgs.jq} . ${managedMcpConfig} > "$tmp"
              fi
            }; then
              if ! ${pkgs.diffutils}/bin/cmp -s "$config" "$tmp" 2>/dev/null; then
                chmod 600 "$tmp"
                mv "$tmp" "$config"
              else
                rm -f "$tmp"
              fi
            else
              rm -f "$tmp"
              exit 1
            fi
          ''
        );

        # First install only; offline rebuilds retry on the next activation.
        home.activation.antigravityBootstrap = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
          if [ ! -x ${lib.escapeShellArg agy} ]; then
            ${lib.getExe pkgs.curl} -fsSL --connect-timeout 10 https://antigravity.google/cli/install.sh \
              | PATH="${
                lib.makeBinPath [
                  pkgs.coreutils
                  pkgs.bash
                ]
              }:$PATH" bash -s -- --skip-path --skip-aliases \
              || echo "antigravity: agy install failed; retrying on the next rebuild" >&2
          fi
        '';

        # Registers the provider once; T3 Code owns the file afterwards.
        home.activation.antigravityT3Provider = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
          settings=${lib.escapeShellArg t3Settings}
          if [ -f "$settings" ] && ! ${lib.getExe pkgs.jq} -e '.providerInstances.antigravity' "$settings" >/dev/null; then
            tmp=$(mktemp)
            ${lib.getExe pkgs.jq} '.providerInstances.antigravity = {driver: "antigravity", enabled: true, config: {}}' "$settings" > "$tmp" \
              && cat "$tmp" > "$settings"
            rm -f "$tmp"
          fi
        '';
      };
  };
}
