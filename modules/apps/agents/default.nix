{
  config,
  constants,
  lib,
  pkgs,
  username,
  ...
}:
let
  cfg = config.apps.agents;

  pinnedSkills = import ./_skill-sources.nix { inherit (pkgs) fetchFromGitHub; };

  # Local skills stay editable in the repo, with one link per skill.
  skillsDir = "${constants.homeDir}/.config/home/modules/apps/agents/skills";
  localSkills = builtins.attrNames (
    lib.filterAttrs (_: type: type == "directory") (builtins.readDir ./skills)
  );
  retiredSkills = lib.subtractLists (builtins.attrNames pinnedSkills ++ localSkills) (
    import ./_retired-skills.nix
  );

  # Codex and OpenCode read ~/.agents/skills directly.
  linkedDirs = [
    ".agents/skills"
    ".claude/skills"
  ]
  ++ lib.optional config.apps.antigravity.enable ".gemini/config/skills";

  linkSkillsSnippet = ''
    agent_skill_source=${lib.escapeShellArg skillsDir}
    if [ -L "$HOME/.agents/skills" ]; then
      if [ "$(readlink "$HOME/.agents/skills")" != "$agent_skill_source" ]; then
        echo "agents: unexpected skills directory symlink: $HOME/.agents/skills" >&2
        exit 1
      fi
      rm "$HOME/.agents/skills"
    fi
    retired_marker="$HOME/.agents/.retired-skills-removed"
    if [ ! -e "$retired_marker" ]; then
      rm -f "$HOME/.agents/.skill-lock.json"
    fi
    for agent_skill_dir in ${lib.escapeShellArgs linkedDirs}; do
      agent_skill_dir="$HOME/$agent_skill_dir"
      mkdir -p "$agent_skill_dir"
      if [ ! -e "$retired_marker" ]; then
        for skill_name in ${lib.escapeShellArgs retiredSkills}; do
          rm -rf "''${agent_skill_dir:?}/$skill_name"
        done
      fi
      # Unlink every pin first, so one dropped from the config goes away.
      for existing_skill in "$agent_skill_dir"/*; do
        case "$(readlink "$existing_skill" || true)" in
          /nix/store/*-source/*) rm -f "$existing_skill" ;;
        esac
      done
      # A pin replaces a copy the skills CLI installed under the same name.
      ${lib.concatStringsSep "\n      " (
        lib.mapAttrsToList (name: source: ''
          rm -rf "''${agent_skill_dir:?}"/${lib.escapeShellArg name}
          ln -s ${lib.escapeShellArg source} "$agent_skill_dir"/${lib.escapeShellArg name}'') pinnedSkills
      )}
      for skill_name in ${lib.escapeShellArgs localSkills}; do
        if [ -e "$agent_skill_dir/$skill_name" ] && [ ! -L "$agent_skill_dir/$skill_name" ]; then
          echo "agents: local skill would overwrite an installed directory: $agent_skill_dir/$skill_name" >&2
          exit 1
        fi
        ln -sfn "$agent_skill_source/$skill_name" "$agent_skill_dir/$skill_name"
      done
      # Drop dangling links from skills that were removed or renamed.
      for existing_skill in "$agent_skill_dir"/*; do
        if [ -L "$existing_skill" ] && [ ! -e "$existing_skill" ]; then
          rm -f "$existing_skill"
        fi
      done
    done
    touch "$retired_marker"
  '';
in
{
  imports = [
    (lib.mkAliasOptionModule
      [
        "apps"
        "agent-skills"
        "enable"
      ]
      [
        "apps"
        "agents"
        "enable"
      ]
    )
  ];

  options.apps.agents = {
    enable = lib.mkEnableOption "Enable declaratively managed global Agent Skills and AGENTS.md";
  };

  config = lib.mkIf cfg.enable {
    # Only for trying skills by hand. It deliberately has no postUpdate hook, so
    # nothing it installs updates by itself.
    apps.javascript-toolchain.npm.cliPackages.skills.package = "skills@latest";

    home-manager.users.${username} =
      { lib, ... }:
      lib.mkMerge [
        {
          # Global AGENTS.md - single source of truth for all agents.
          # Deployed to every harness so instructions stay consistent
          # regardless of which CLI is driving the session.
          home.file.".codex/AGENTS.md".source = ./AGENTS.md;
          home.file.".claude/CLAUDE.md".source = ./AGENTS.md;
          home.file.".claude/AGENTS.md".source = ./AGENTS.md;
          xdg.configFile."opencode/AGENTS.md".source = ./AGENTS.md;

          # Agent shells start in the project directory. Load the project's
          # approved environment using direnv/devenv's own cache. Login PATH
          # resets must not leave inherited activation flags hiding the tools.
          home.file.".config/agent-shell/env.sh".source = ./agent-env.sh;
          home.file.".local/bin/timeout" = {
            executable = true;
            text = ''
              #!/bin/sh
              exec ${pkgs.coreutils}/bin/timeout "$@"
            '';
          };
          programs.bash.profileExtra = lib.mkAfter ''
            if [ -r "$HOME/.config/agent-shell/env.sh" ]; then
              . "$HOME/.config/agent-shell/env.sh"
            fi
          '';
          programs.zsh.envExtra = lib.mkAfter ''
            if [ -r "$HOME/.config/agent-shell/env.sh" ]; then
              . "$HOME/.config/agent-shell/env.sh"
            fi
          '';

          home.activation.linkSkills = lib.hm.dag.entryAfter [ "writeBoundary" ] linkSkillsSnippet;
        }
      ];
  };
}
