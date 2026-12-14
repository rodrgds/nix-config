{
  lib,
  config,
  pkgs,
  username,
  constants,
  ...
}:
let
  cfg = config.apps.obsidian;
  liveSyncCfg = cfg.liveSync;
  inherit (constants) homeDir isDarwin isLinux;

  obsidianConfigDir =
    if isDarwin then
      "${homeDir}/Library/Application Support/obsidian"
    else
      "${homeDir}/.config/obsidian";

  # Self-hosted LiveSync release used to bootstrap a vault. Obsidian's own
  # plugin updater owns later updates, so these files are copied, not linked.
  liveSyncVersion = "1.0.54";
  liveSyncAsset =
    name: hash:
    pkgs.fetchurl {
      url = "https://github.com/vrtmrz/obsidian-livesync/releases/download/${liveSyncVersion}/${name}";
      inherit hash;
    };
  liveSyncPlugin = pkgs.linkFarm "obsidian-livesync-${liveSyncVersion}" {
    "main.js" = liveSyncAsset "main.js" "sha256-RPk8L4f5A8Hl+e1t4kAY/QWbdzKTiePIrpbFI2ySJhQ=";
    "manifest.json" =
      liveSyncAsset "manifest.json" "sha256-9RcFE5IPHGPUNUC77tpD101ghCfjGPwBJjaxWGssYBM=";
    "styles.css" = liveSyncAsset "styles.css" "sha256-6Pm1iBxPAEinMkW6hnnVxP2X67GCyr40XXWwbjP2jtQ=";
  };

  couchHost = "rgo-nas.long-barometric.ts.net:8443";
  couchDatabase = "secondbrain";
  # A non-admin user whose access is limited to the vault database. The
  # CouchDB server admin password is kept in sops as nas_couchdb_admin_password
  # for maintenance only and is not deployed to any machine.
  couchUser = "obsidian";
  remoteId = "rgo-nas-couchdb";

  # Community plugins every device runs. Their files and settings, the
  # Minimal theme and the rgo snippet are installed once on one device and
  # reach the others through LiveSync's hidden-file sync. rgo-site and the
  # rgo snippet are built from ~/dev/personal-website (bun run
  # plugin:install), paper-planner from ~/dev/obsidian-paper-planner.
  # LiveSync itself stays out: its data.json holds this device's settings.
  # The Android phone is not managed by Nix: after changing what is shared,
  # also merge liveSyncManaged into its LiveSync data.json (vault at
  # Documents/2ndbrain), with Obsidian stopped, or it keeps the old patterns.
  sharedPlugins = [
    "rgo-site"
    "paper-planner"
    "obsidian-minimal-settings"
    "obsidian-hider"
    "homepage"
    "notebook-navigator"
  ];
  # Patterns are tested against folders too, so the parent folders must
  # match or the scan never descends into them.
  internalFilePatterns = lib.concatStringsSep ", " [
    ''^\.obsidian$''
    ''^\.obsidian\/(plugins|themes|snippets)$''
    ''^\.obsidian\/plugins\/(${lib.concatStringsSep "|" sharedPlugins})(\/|$)''
    ''^\.obsidian\/themes\/Minimal(\/|$)''
    ''^\.obsidian\/snippets\/rgo\.css$''
    ''^\.obsidian\/(appearance|community-plugins|daily-notes)\.json$''
  ];

  # Sync mode and the hidden files to sync. Activation writes these into an
  # existing data.json too, so a rebuild brings a device up to date; restart
  # Obsidian afterwards, since a running LiveSync keeps its loaded settings
  # and writes them back when they change.
  liveSyncManaged = {
    # LiveSync's "LiveSync" preset: one continuous replication pushes each
    # saved change and receives the other devices' changes within seconds.
    # The periodic preset (a run every 60 s plus batched saves) took one to
    # two minutes from one device to another.
    liveSync = true;
    periodicReplication = false;
    syncOnStart = false;
    syncOnFileOpen = false;
    syncAfterMerge = false;
    batchSave = false;
    syncInternalFiles = true;
    syncInternalFilesTargetPatterns = internalFilePatterns;
  };
  liveSyncManagedSettings = pkgs.writeText "obsidian-livesync-managed.json" (
    builtins.toJSON liveSyncManaged
  );

  # Non-default values that LiveSync's own CouchDB Setup URI generator
  # (utils/setup/generate_setup_uri.ts, commonlib 0.9.1) produces, minus
  # end-to-end encryption, which this vault does not use. The plugin merges
  # missing keys from its defaults. The CouchDB password and the document ID
  # key, which every device must share, are added from sops at activation.
  liveSyncSettings = pkgs.writeText "obsidian-livesync-settings.json" (
    builtins.toJSON (
      {
        couchDB_URI = "https://${couchHost}";
        couchDB_USER = couchUser;
        couchDB_DBNAME = couchDatabase;
        encryptInternalMetadata = true;
        idDerivationVersion = 1;
        pathNormalizationVersion = 1;
        concurrencyOfReadChunksOnline = 30;
        minimumIntervalOfReadChunksOnline = 25;
        usePluginSyncV2 = true;
        # The rgo-site plugin shows one combined sync and publish status;
        # LiveSync's own overlay and status bar text stay hidden. Warn only if
        # the database passes 2 GB (unset, LiveSync asks on every start).
        showStatusOnEditor = false;
        showStatusOnStatusbar = false;
        notifyThresholdOfRemoteStorageSize = 2000;
        handleFilenameCaseSensitive = false;
        activeConfigurationId = remoteId;
        isConfigured = true;
      }
      // liveSyncManaged
    )
  );
in
{
  options.apps.obsidian = {
    enable = lib.mkEnableOption "Enable Obsidian";

    liveSync = {
      enable = lib.mkEnableOption "a Self-hosted LiveSync vault backed by the rgo-nas CouchDB";
      vaultPath = lib.mkOption {
        type = lib.types.str;
        default = "${homeDir}/2ndbrain";
        description = ''
          Vault seeded with LiveSync. Keep it outside Syncthing folders: two
          sync engines on one folder corrupt or duplicate notes.
        '';
      };
    };
  };

  config = lib.mkIf cfg.enable (
    lib.mkMerge [
      # Linux: Install via nixpkgs
      (lib.optionalAttrs isLinux {
        environment.systemPackages = [ pkgs.obsidian ];
      })
      # Darwin: Install via Homebrew cask
      (lib.optionalAttrs isDarwin {
        homebrew.casks = [ "obsidian" ];
      })

      (lib.mkIf liveSyncCfg.enable {
        home-manager.users.${username} =
          { config, lib, ... }:
          let
            secrets = config.sops.secrets;
          in
          {
            sops.secrets = {
              obsidian_livesync_couchdb_password = { };
              # LiveSync 1.0.54 refuses a plain idDerivationKey in data.json.
              # It stores the key encrypted with its default configuration
              # passphrase, which is a public constant, so this ciphertext is
              # as sensitive as the plain obsidian_livesync_id_key it came from.
              obsidian_livesync_id_key_encrypted = { };
            };

            # Seeds the vault once and leaves later state to Obsidian and the
            # plugin: plugin files and data.json are written only when absent,
            # so in-app updates and setting changes survive rebuilds. Delete
            # data.json to re-seed it from sops. Secrets reach jq through
            # --rawfile, never the Nix store or process arguments.
            # On macOS, sops-nix decrypts in a launchd agent after its
            # activation step returns, and the previous generation's files stay
            # readable meanwhile. Remember the generation that was live before
            # sops-nix ran so seeding can wait for the new one instead of
            # reading stale values.
            home.activation.obsidianLiveSyncSecretsGeneration = lib.hm.dag.entryBefore [ "sops-nix" ] ''
              obsidianSecretsGeneration="$(readlink ${lib.escapeShellArg config.sops.defaultSymlinkPath} 2>/dev/null || true)"
            '';

            home.activation.obsidianLiveSync =
              lib.hm.dag.entryAfter
                [
                  "writeBoundary"
                  "sops-nix"
                ]
                ''
                  vault=${lib.escapeShellArg liveSyncCfg.vaultPath}
                  pluginDir="$vault/.obsidian/plugins/obsidian-livesync"
                  jq=${pkgs.jq}/bin/jq
                  ${pkgs.coreutils}/bin/mkdir -p "$pluginDir"

                  if [ ! -f "$pluginDir/main.js" ]; then
                    for file in main.js manifest.json styles.css; do
                      ${pkgs.coreutils}/bin/install -m 0644 ${liveSyncPlugin}/$file "$pluginDir/$file"
                    done
                  fi

                  plugins="$vault/.obsidian/community-plugins.json"
                  if [ ! -f "$plugins" ] || ! "$jq" -e 'type == "array"' "$plugins" >/dev/null 2>&1; then
                    echo '[]' > "$plugins"
                  fi
                  # The shared plugins arrive through LiveSync; Obsidian loads
                  # them at its next start once their files are there. Listing
                  # them all keeps a new device's file equal to the shared one.
                  for id in obsidian-livesync ${lib.concatStringsSep " " sharedPlugins}; do
                    if ! "$jq" -e --arg id "$id" 'any(.[]; . == $id)' "$plugins" >/dev/null; then
                      "$jq" --arg id "$id" '. + [$id]' "$plugins" > "$plugins.tmp" && mv "$plugins.tmp" "$plugins"
                    fi
                  done

                  # Start on Minimal with the rgo snippet, so a fresh
                  # appearance.json does not sync defaults over the shared one.
                  appearance="$vault/.obsidian/appearance.json"
                  if [ ! -f "$appearance" ]; then
                    echo '{"cssTheme":"Minimal","enabledCssSnippets":["rgo"]}' > "$appearance"
                  fi

                  data="$pluginDir/data.json"
                  if [ -f "$data" ]; then
                    if (
                      umask 077
                      "$jq" -s '.[0] + .[1]' "$data" ${liveSyncManagedSettings} > "$data.tmp"
                    ) && ! ${pkgs.diffutils}/bin/cmp -s "$data.tmp" "$data"; then
                      mv "$data.tmp" "$data"
                      echo "obsidian: updated LiveSync sync settings in $vault; restart Obsidian" >&2
                    else
                      rm -f "$data.tmp"
                    fi
                  else
                    password=${lib.escapeShellArg secrets.obsidian_livesync_couchdb_password.path}
                    idKey=${lib.escapeShellArg secrets.obsidian_livesync_id_key_encrypted.path}
                    for _attempt in {1..30}; do
                      ${
                        if isDarwin then
                          ''
                            [ "$(readlink ${lib.escapeShellArg config.sops.defaultSymlinkPath} 2>/dev/null || true)" != "''${obsidianSecretsGeneration:-}" ] \
                              && [ -r "$password" ] && [ -r "$idKey" ] && break
                          ''
                        else
                          ''
                            [ -r "$password" ] && [ -r "$idKey" ] && break
                          ''
                      }
                      sleep 1
                    done
                    if [ -r "$password" ] && [ -r "$idKey" ]; then
                      if (
                        umask 077
                        "$jq" \
                          --rawfile password "$password" \
                          --rawfile idKey "$idKey" \
                          --arg remoteId ${lib.escapeShellArg remoteId} \
                          --arg host ${lib.escapeShellArg couchHost} \
                          --arg user ${lib.escapeShellArg couchUser} \
                          --arg db ${lib.escapeShellArg couchDatabase} '
                            def trim: sub("\\s+$"; "");
                            ($password | trim) as $pw
                            | . + {
                                couchDB_PASSWORD: $pw,
                                encryptedIdDerivationKey: ($idKey | trim),
                                remoteConfigurations: {
                                  ($remoteId): {
                                    id: $remoteId,
                                    name: "CouchDB \($host)",
                                    uri: "sls+https://\($user | @uri):\($pw | @uri)@\($host)/?db=\($db | @uri)",
                                    isEncrypted: false
                                  }
                                }
                              }
                          ' ${liveSyncSettings} > "$data.tmp"
                      ); then
                        mv "$data.tmp" "$data"
                        echo "obsidian: seeded LiveSync settings in $vault" >&2
                      else
                        rm -f "$data.tmp"
                        echo "obsidian: could not build LiveSync settings, skipping" >&2
                      fi
                    else
                      echo "obsidian: LiveSync secrets were not provisioned within 30 seconds, skipping settings" >&2
                    fi
                  fi

                  # Register the vault so it appears in Obsidian's vault switcher.
                  # Obsidian rewrites this file while running; the next rebuild
                  # adds the entry again if it was dropped.
                  registry=${lib.escapeShellArg "${obsidianConfigDir}/obsidian.json"}
                  ${pkgs.coreutils}/bin/mkdir -p "$(dirname "$registry")"
                  if [ ! -f "$registry" ] || ! "$jq" -e '.vaults | type == "object"' "$registry" >/dev/null 2>&1; then
                    echo '{"vaults":{}}' > "$registry"
                  fi
                  if ! "$jq" -e --arg path "$vault" 'any(.vaults[]; .path == $path)' "$registry" >/dev/null; then
                    id="$(${pkgs.openssl}/bin/openssl rand -hex 8)"
                    "$jq" --arg id "$id" --arg path "$vault" --argjson ts "$(date +%s)000" \
                      '.vaults[$id] = { path: $path, ts: $ts }' "$registry" > "$registry.tmp" \
                      && mv "$registry.tmp" "$registry"
                  fi
                '';
          };
      })
    ]
  );
}
