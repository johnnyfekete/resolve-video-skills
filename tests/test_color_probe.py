import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "skills" / "video-color" / "scripts"))

from probe import INPUT_FORMATS, detect_input, parse_ffprobe, role  # noqa: E402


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
        self.assertEqual((fmt["input"], fmt["input_note"]), ("hlg", None))

    def test_pq(self):
        fmt = parse_ffprobe(ffprobe("smpte2084", "bt2020", "bt2020nc"))
        self.assertTrue(fmt["hdr"])
        self.assertEqual((fmt["input"], fmt["input_note"]), ("pq", None))

    def test_sdr_prores_no_make(self):
        fmt = parse_ffprobe(ffprobe("bt709", "bt709", "bt709", codec="prores", pix_fmt="yuv422p10le"))
        self.assertFalse(fmt["hdr"])
        self.assertFalse(fmt["camera"])
        self.assertEqual((fmt["input"], fmt["input_note"]), ("rec709", None))

    def test_untagged_file_is_sdr_without_a_note(self):
        fmt = parse_ffprobe(ffprobe(None, codec="prores", pix_fmt="yuv444p12le"))
        self.assertFalse(fmt["hdr"])
        self.assertFalse(fmt["camera"])
        self.assertEqual(fmt["bit_depth"], 12)
        self.assertEqual((fmt["input"], fmt["input_note"]), ("rec709", None))
        cam = parse_ffprobe(ffprobe(None, pix_fmt="yuv420p", tags={"make": "Canon"}))
        self.assertEqual((cam["input"], cam["input_note"]), ("rec709", None))

    def test_stream_level_make_tag_counts_as_camera(self):
        data = ffprobe("bt709")
        data["streams"][0]["tags"] = {"make": "Sony"}
        self.assertTrue(parse_ffprobe(data)["camera"])

    def test_apple_log_is_a_guess_with_a_note(self):
        fmt = parse_ffprobe(ffprobe(None, "bt2020", "bt2020nc", codec="prores", pix_fmt="yuv422p10le",
                                    tags={"com.apple.quicktime.make": "Apple"}))
        self.assertEqual(fmt["input"], "applelog")
        self.assertIn("Apple Log", fmt["input_note"])

    def test_log_named_in_a_tag(self):
        for text, name in (("S-Log3 / S-Gamut3.Cine", "slog3-sgamut3cine"), ("gamma: s-log3", "slog3-sgamut3"),
                           ("V-Log", "vlog"), ("Canon Log 3", "clog3"), ("D-Log", "dlog"),
                           ("F-Log2", "flog2"), ("N-Log", "nlog"), ("LogC4", "logc4"), ("Log C", "logc3")):
            fmt = parse_ffprobe(ffprobe(None, tags={"comment": text}))
            self.assertEqual(fmt["input"], name, text)
            self.assertIn("metadata tag", fmt["input_note"])

    def test_ordinary_words_are_not_log_formats(self):
        fmt = parse_ffprobe(ffprobe("bt709", "bt709", tags={"title": "My vlog about a dialog and a catalog"}))
        self.assertEqual((fmt["input"], fmt["input_note"]), ("rec709", None))

    def test_a_stated_hdr_transfer_wins_over_tag_words(self):
        fmt = parse_ffprobe(ffprobe("arib-std-b67", "bt2020", tags={"comment": "S-Log3"}))
        self.assertEqual(fmt["input"], "hlg")

    def test_unknown_format_is_rec709_with_a_note(self):
        name, note = detect_input({"transfer": "linear", "primaries": "bt709", "bit_depth": 10})
        self.assertEqual(name, "rec709")
        self.assertIn("not recognised", note)
        name, note = detect_input({"transfer": "unknown", "primaries": "bt2020", "bit_depth": 10}, make="Sony")
        self.assertEqual(name, "rec709")
        self.assertIn("not recognised", note)


class InputTableTest(unittest.TestCase):
    def test_every_row_has_what_the_first_node_needs(self):
        for name, row in INPUT_FORMATS.items():
            self.assertTrue(row["label"], name)
            self.assertTrue(row["space"].endswith("_COLORSPACE"), name)
            self.assertIn("GAMMA", row["gamma"], name)
            self.assertIsInstance(row["inverse_ootf"], bool, name)

    def test_the_formats_this_skill_detects(self):
        self.assertEqual((INPUT_FORMATS["hlg"]["space"], INPUT_FORMATS["hlg"]["gamma"]),
                         ("REC2020_COLORSPACE", "GAMMA_REC2100_HLG_EOTF"))
        self.assertEqual((INPUT_FORMATS["pq"]["space"], INPUT_FORMATS["pq"]["gamma"]),
                         ("REC2020_COLORSPACE", "GAMMA_REC2100_PQ_EOTF"))
        self.assertEqual((INPUT_FORMATS["rec709"]["space"], INPUT_FORMATS["rec709"]["gamma"]),
                         ("REC709_COLORSPACE", "TWOPOINTFOUR_GAMMA"))
        self.assertEqual((INPUT_FORMATS["applelog"]["space"], INPUT_FORMATS["applelog"]["gamma"]),
                         ("REC2020_COLORSPACE", "APPLE_LOG_GAMMA"))
        self.assertFalse(INPUT_FORMATS["applelog"]["inverse_ootf"])     # camera log is scene-referred
        self.assertTrue(INPUT_FORMATS["hlg"]["inverse_ootf"])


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
