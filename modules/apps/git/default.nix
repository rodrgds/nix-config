{
  lib,
  config,
  pkgs,
  username,
  constants,
  ...
}:
let
  cfg = config.apps.git;
  inherit (constants)
    isDarwin
    fullname
    email
    homeDir
    sshPublicKeys
    ;
in
{
  options.apps.git = {
    enable = lib.mkEnableOption "Enable Git";
  };

  config = lib.mkIf cfg.enable {
    environment.systemPackages = [ pkgs.git ];

    home-manager.users.${username} =
      { config, ... }:
      {
        programs.git = {
          enable = true;
          settings = {
            gpg.format = "ssh";
            user = {
              inherit email;
              name = fullname;
              signingKey = "${homeDir}/.ssh/id_ed25519.pub";
            };
            commit.gpgsign = true;
            init.defaultBranch = "main";
            pull.rebase = true;
            push.autoSetupRemote = true;

            gpg.ssh.allowedSignersFile = "${homeDir}/.config/git/allowed_signers";

            # macOS-specific: use osxkeychain for credential storage
            credential.helper = lib.mkIf isDarwin "osxkeychain";

            # Work laptop: global pre-push guard installed by the employer's install-guard.sh.
            # Its other hooks pass through to each repository's .git/hooks. Tools that refuse a
            # global hooksPath (prek, pre-commit) install with GIT_CONFIG_GLOBAL=/dev/null.
            core.hooksPath = lib.mkIf isDarwin "${homeDir}/.augusta/git-hooks";
          };
        };

        home.file.".config/git/allowed_signers".text =
          let
            keys = lib.attrValues sshPublicKeys;
            mkSignerLine = key: "${email} ${key}\n";
          in
          lib.concatMapStrings mkSignerLine keys;
      };
  };
}
