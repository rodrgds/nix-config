#!/usr/bin/env python3
"""Run skill activation against a home left behind by the retired skills CLI."""

import json
from pathlib import Path
import subprocess
import tempfile


repo = Path(__file__).resolve().parents[3]
# Building the file also fetches every pinned skill it refers to.
expression = f"""
let
  flake = builtins.getFlake {json.dumps('path:' + str(repo))};
  cfg = flake.darwinConfigurations.rgo-laptop;
in cfg.pkgs.writeText "skill-activation.json" (builtins.toJSON {{
  activation = cfg.config.home-manager.users.rgo.home.activation.linkSkills.data;
  pinned = import {json.dumps(str(repo) + '/modules/apps/agents/_skill-sources.nix')} {{
    inherit (cfg.pkgs) fetchFromGitHub;
  }};
}})
"""
built = subprocess.check_output(
    ["nix", "build", "--no-link", "--print-out-paths", "--impure", "--expr", expression], text=True
).strip()
configuration = json.loads(Path(built).read_text())
pinned = configuration["pinned"]

with tempfile.TemporaryDirectory(prefix="agent-skills-activation-") as directory:
    home = Path(directory)
    script = home / "activate"
    script.write_text("set -euo pipefail\n" + configuration["activation"])
    skills = home / ".agents" / "skills"

    # Directories from the CLI, a skill the user owns, and a dangling link.
    for name in ("wizard", "tdd", "pr", "mine"):
        (skills / name).mkdir(parents=True)
        (skills / name / "SKILL.md").write_text("old\n")
    (skills / "gone").symlink_to(home / "missing")
    (home / ".agents" / ".skill-lock.json").write_text("{}")

    for _ in range(2):
        subprocess.run(["/bin/bash", str(script)], check=True, env={
            "HOME": str(home), "PATH": "/usr/bin:/bin",
        })
        for target in (skills, home / ".claude/skills", home / ".gemini/config/skills"):
            for name, source in pinned.items():
                assert (target / name).readlink() == Path(source), (target, name)
        assert not (skills / "wizard").exists() and not (skills / "tdd").exists()
        assert not (skills / "gone").is_symlink()
        assert (skills / "mine" / "SKILL.md").read_text() == "old\n"
        assert not (home / ".agents" / ".skill-lock.json").exists()

print("Skill activation links pinned skills, retires old ones and keeps private ones")
