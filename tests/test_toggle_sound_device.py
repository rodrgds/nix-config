import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "modules/scripts/toggle_sound_device.sh"
HEADSET = "alsa_output.usb-Logitech_G522_LIGHTSPEED_-_Wireless_Mode_0000000000000000-00.analog-stereo"
SPEAKERS = "alsa_output.pci-0000_0b_00.4.analog-stereo"


class ToggleSoundDeviceTest(unittest.TestCase):
    def run_toggle(self, current, available=True):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wpctl = root / "wpctl"
            wpctl.write_text('''#!/usr/bin/env bash
case "$1" in
  inspect) printf '  * node.name = "%s"\\n' "$CURRENT" ;;
  status)
    if [ "$AVAILABLE" = 1 ]; then
      printf ' │  66. %s [vol: 0.40]\\n' "$SPEAKERS"
      printf ' │  83. %s [vol: 0.40]\\n' "$HEADSET"
    fi ;;
  set-default) echo "$2" > "$RESULT" ;;
esac
''')
            notify = root / "notify-send"
            notify.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$NOTICE"\n')
            wpctl.chmod(0o755)
            notify.chmod(0o755)
            result = root / "result"
            notice = root / "notice"
            process = subprocess.run(
                ["bash", str(SCRIPT)], capture_output=True, text=True,
                env={**os.environ, "PATH": f"{root}:{os.environ['PATH']}",
                     "CURRENT": current, "AVAILABLE": str(int(available)),
                     "SPEAKERS": SPEAKERS, "HEADSET": HEADSET,
                     "RESULT": str(result), "NOTICE": str(notice)},
            )
            return process.returncode, result.read_text().strip() if result.exists() else None, notice.read_text() if notice.exists() else ""

    def test_other_output_recovers_to_headset(self):
        code, target, notice = self.run_toggle("alsa_output.usb-Kingston_HyperX_Quadcast_4110-00.analog-stereo")
        self.assertEqual(code, 0, notice)
        self.assertEqual(target, "83")

    def test_toggle_between_configured_outputs(self):
        for current, expected in [(HEADSET, "66"), (SPEAKERS, "83")]:
            with self.subTest(current=current):
                code, target, _ = self.run_toggle(current)
                self.assertEqual(code, 0)
                self.assertEqual(target, expected)

    def test_unavailable_output_notifies(self):
        code, target, notice = self.run_toggle(SPEAKERS, available=False)
        self.assertNotEqual(code, 0)
        self.assertIsNone(target)
        self.assertIn("Headset is unavailable", notice)


if __name__ == "__main__":
    unittest.main()
