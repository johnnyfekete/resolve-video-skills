"""video-color review sheet: before | after per row, drawn with ffmpeg."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "skills" / "video-color" / "scripts"))

import sheet  # noqa: E402


def _still(path: Path, color: str, size: str) -> Path:
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c={color}:s={size}",
                    "-frames:v", "1", str(path)], check=True)
    return path


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
class ContactSheetTest(unittest.TestCase):
    def test_contact_sheet_dimensions(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            rows = [(_still(d / "a_before.png", "gray", "1920x1080"),
                     _still(d / "a_after.png", "orange", "1920x1080"), "A on_camera"),
                    (_still(d / "b_before.jpg", "blue", "960x540"),
                     _still(d / "b_after.png", "green", "1280x720"), "V2@100 b-roll: it's night")]
            out = sheet.contact_sheet(rows, d / "out" / "sheet.jpg")
            self.assertEqual(out, d / "out" / "sheet.jpg")
            probe = json.loads(subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                 "stream=width,height", "-of", "json", str(out)],
                capture_output=True, text=True, check=True).stdout)["streams"][0]
            self.assertEqual((probe["width"], probe["height"]), (1920, 2 * 540))

    def test_single_row(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            rows = [(_still(d / "a.png", "gray", "640x360"), _still(d / "b.png", "red", "640x360"), "A")]
            out = sheet.contact_sheet(rows, d / "sheet.jpg")
            probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height",
                                    "-of", "csv=p=0", str(out)], capture_output=True, text=True).stdout
            self.assertEqual(probe.strip(), "1920,540")

    def test_no_rows_is_an_error(self):
        with self.assertRaises(ValueError):
            sheet.contact_sheet([], Path("unused.jpg"))


if __name__ == "__main__":
    unittest.main()
