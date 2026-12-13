import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from tools import ui  # noqa: E402


class UiTest(unittest.TestCase):
    def test_region_from_file_name(self):
        self.assertEqual(ui.guess_region("Gradius (Europe).nes"), "pal")
        self.assertEqual(ui.guess_region("Zelda (E).nes"), "pal")
        self.assertEqual(ui.guess_region("Super Mario Bros. (JU).nes"), "ntsc")
        self.assertEqual(ui.guess_region("Fire_Emblem_Unl.nes"), "ntsc")

    def test_trace_header_without_reading_it_all(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "t.json")
            with open(p, "w") as f:
                json.dump({"format": "nes2st-trace", "version": 1,
                           "rom": {"sha1": "ab12", "mapper": 0}, "region": "pal",
                           "frames": 77, "executed": {"b0": {str(i): i for i in range(9999)}}},
                          f, indent=1)
            h = ui.trace_header(p)
            self.assertEqual(h, {"sha1": "ab12", "region": "pal", "frames": 77})
            self.assertEqual(ui.find_traces("ab12", [d])[0][0], p)
            self.assertEqual(ui.find_traces("ffff", [d]), [])

    def test_build_command(self):
        b = dict(ui.BUILD_DEFAULTS, region="ntsc", top=16, prg_name="SMB", check=300,
                 check_input="inputs/smb.txt")
        argv = ui.build_argv("smb.nes", ["a.json", "b.json"], b)
        line = ui.shell_line(argv)
        self.assertTrue(line.startswith("python3 -m tools.st smb.nes a.json b.json"))
        for part in ("--top 16", "--prg-name SMB", "--check 300", "--check-input inputs/smb.txt"):
            self.assertIn(part, line)
        self.assertNotIn("--max-skip", line)        # defaults are left out
        self.assertNotIn("source", line)            # (written by default)


if __name__ == "__main__":
    unittest.main()
