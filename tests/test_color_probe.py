import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "skills" / "video-color" / "scripts"))

from probe import parse_ffprobe, resolve_input_space, role  # noqa: E402


def ffprobe(transfer=None, primaries=None, matrix=None, codec="hevc", pix_fmt="yuv420p10le",
            tags=None):
    stream = {"codec_type": "video", "codec_name": codec, "pix_fmt": pix_fmt}
    if transfer:
        stream["color_transfer"] = transfer
    if primaries:
        stream["color_primaries"] = primaries
    if matrix:
        stream["color_space"] = matrix
    return {"streams": [stream], "format": {"tags": tags or {}}}


class ParseFfprobeTest(unittest.TestCase):
    def test_hlg_iphone(self):
        fmt = parse_ffprobe(ffprobe("arib-std-b67", "bt2020", "bt2020nc",
                                    tags={"com.apple.quicktime.make": "Apple"}))
        self.assertTrue(fmt["hdr"])
        self.assertTrue(fmt["camera"])
        self.assertEqual(fmt["bit_depth"], 10)
        self.assertEqual(resolve_input_space(fmt), "Rec.2100 HLG")

    def test_pq(self):
        fmt = parse_ffprobe(ffprobe("smpte2084", "bt2020", "bt2020nc"))
        self.assertTrue(fmt["hdr"])
        self.assertEqual(resolve_input_space(fmt), "Rec.2100 ST2084")

    def test_sdr_prores_no_make(self):
        fmt = parse_ffprobe(ffprobe("bt709", "bt709", "bt709", codec="prores", pix_fmt="yuv422p10le"))
        self.assertFalse(fmt["hdr"])
        self.assertFalse(fmt["camera"])
        self.assertEqual(resolve_input_space(fmt), "Rec.709 Gamma 2.4")

    def test_unknown_transfer_defaults_sdr(self):
        fmt = parse_ffprobe(ffprobe(None, codec="prores", pix_fmt="yuv444p12le"))
        self.assertFalse(fmt["hdr"])
        self.assertFalse(fmt["camera"])
        self.assertEqual(fmt["bit_depth"], 12)
        self.assertEqual(resolve_input_space(fmt), "Rec.709 Gamma 2.4")

    def test_stream_level_make_tag_counts_as_camera(self):
        data = ffprobe("bt709")
        data["streams"][0]["tags"] = {"make": "Sony"}
        self.assertTrue(parse_ffprobe(data)["camera"])


WORK = Path("/proj")


def item(path, track=1, start=0):
    return {"clip": Path(path).name, "path": path, "track": track, "start": start}


CAM = {"hdr": False, "camera": True}
NOCAM = {"hdr": False, "camera": False}


class RoleTest(unittest.TestCase):
    def test_role_graphic_under_generated(self):
        it = item("/proj/generated/broll/x.mov")
        self.assertEqual(role(it, CAM, set(), WORK), "graphic")

    def test_role_graphic_no_camera(self):
        self.assertEqual(role(item("/m/a.mov"), NOCAM, set(), WORK), "graphic")

    def test_on_camera_key_wins_over_missing_camera_tags(self):
        # e.g. a talking head exported from another app, which drops the camera tags
        it = item("/m/a.mov", track=1, start=100)
        self.assertEqual(role(it, NOCAM, {"V1@100"}, WORK), "on_camera")

    def test_generated_wins_over_on_camera_key(self):
        it = item("/proj/generated/broll/x.mov", track=1, start=100)
        self.assertEqual(role(it, CAM, {"V1@100"}, WORK), "graphic")

    def test_role_on_camera(self):
        it = item("/m/a.mov", track=1, start=100)
        self.assertEqual(role(it, CAM, {"V1@100"}, WORK), "on_camera")

    def test_role_graphic_dotdot_path_resolved(self):
        it = item("/proj/generated/../generated/x.mov")
        self.assertEqual(role(it, CAM, set(), WORK), "graphic")
        out = item("/proj/generated/../src/x.mov")
        self.assertEqual(role(out, CAM, set(), WORK), "broll")

    def test_role_broll(self):
        self.assertEqual(role(item("/m/a.mov", start=5), CAM, {"V1@100"}, WORK), "broll")


if __name__ == "__main__":
    unittest.main()
