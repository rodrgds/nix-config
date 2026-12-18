claude_home=$1
shared_skills=$2
managed_config=$3
managed_settings=$4
# The rest are CLAUDE_CONFIG_DIR profiles, each followed by its own managed
# config (one or more MCP servers per profile). A profile keeps .claude.json,
# settings.json and skills at its own top level.
shift 4

temporaries=()
trap 'rm -f "${temporaries[@]}"' EXIT

install_config() {
  if ! cmp -s "$1" "$2"; then
    chmod 600 "$2"
    mv "$2" "$1"
  fi
}

configure() {
  local config_file=$1 settings_file=$2 skills_dir=$3 managed_config=$4
  local temporary_config temporary_settings

  mkdir -p "$skills_dir"
  temporary_config=$(mktemp "$config_file.XXXXXX")
  temporary_settings=$(mktemp "$settings_file.XXXXXX")
  temporaries+=("$temporary_config" "$temporary_settings")

  # Account state and user-defined servers share this file with MCP wiring.
  if [ -f "$config_file" ]; then
    jq --slurpfile managed "$managed_config" \
      '.mcpServers = ((.mcpServers // {}) + $managed[0].mcpServers)' \
      "$config_file" > "$temporary_config"
  else
    jq . "$managed_config" > "$temporary_config"
  fi

  # Claude settings stay mutable, but managed values win.
  if [ -f "$settings_file" ]; then
    jq --slurpfile managed "$managed_settings" \
      '.attribution = ((.attribution | if type == "object" then . else {} end) + $managed[0].attribution)' \
      "$settings_file" > "$temporary_settings"
  else
    jq . "$managed_settings" > "$temporary_settings"
  fi

  install_config "$config_file" "$temporary_config"
  install_config "$settings_file" "$temporary_settings"

  for skill in "$shared_skills"/*; do
    [ -f "$skill/SKILL.md" ] || continue
    target="$skills_dir/$(basename "$skill")"
    if [ -e "$target" ] && [ ! -L "$target" ]; then
      printf 'claude-code: preserving existing skill %s\n' "$target" >&2
      continue
    fi
    ln -sfn "$skill" "$target"
  done
}

configure "$claude_home/.claude.json" "$claude_home/.claude/settings.json" \
  "$claude_home/.claude/skills" "$managed_config"

while [ "$#" -ge 2 ]; do
  configure "$1/.claude.json" "$1/settings.json" "$1/skills" "$2"
  shift 2
done
