"""Grade files (.drx): the zstd container, the schema-less protobuf, and the shipped template."""
import json
import struct
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / "skills" / "video-color"
sys.path.insert(0, str(SKILL / "scripts"))

import drx  # noqa: E402

TEMPLATE = SKILL / "assets" / "nodes_template.drx"
LOOK = json.loads((SKILL / "assets" / "look.json").read_text())


def node(label, values=None, ofx=None):
    """A node message the way Resolve writes it (see drx.py for the field numbers)."""
    fs = [(6, 2, label.encode())]
    if values is not None:
        entries = [(3, 2, drx.encode([(1, 0, pid), (2, 2, drx.encode([drx._value_typed(v)]))]))
                   for pid, v in values.items()]
        group = drx.encode([(1, 0, 1)] + entries)
        fs.append((9, 2, drx.encode([(1, 2, drx.encode([(1, 0, 1), (6, 2, drx.encode([(2, 2, group)]))]))])))
    if ofx is not None:
        params = [(5, 2, drx.encode([(1, 2, k.encode()), (2, 2, drx.encode([drx._value(v)]))]))
                  for k, v in ofx.items()]
        plugin = drx.encode([(2, 2, drx.CST_PLUGIN.encode())] + params)
        tool = drx.encode([(1, 0, 3221225607), (2, 2, drx.encode([(21, 2, plugin)]))])
        fs.append((10, 2, drx.encode([(1, 2, tool)])))
    return (7, 2, drx.encode(fs))


def body(*nodes):
    return drx.encode([(1, 2, drx.encode([(1, 0, 12), *nodes])), (3, 2, drx.encode([(4, 0, 190)]))])


class ZstdTest(unittest.TestCase):
    def test_stored_frame_round_trips_without_a_library(self):
        for data in (b"", b"abc", bytes(range(256)) * 700):     # the last one spans two blocks
            frame = drx.zstd_store(data)
            self.assertEqual(frame[:4], drx.ZSTD_MAGIC)
            self.assertEqual(drx._stored(frame), data)
            self.assertEqual(drx.zstd_decompress(frame), data)

    def test_stored_frame_is_valid_zstd(self):
        try:
            from compression import zstd
        except ImportError:
            self.skipTest("no zstd library in this Python")
        data = b"grade " * 5000
        self.assertEqual(zstd.decompress(drx.zstd_store(data)), data)
        self.assertEqual(drx.zstd_decompress(zstd.compress(data)), data)   # a compressed frame

    def test_rle_block(self):
        frame = drx.ZSTD_MAGIC + b"\x20\x05" + struct.pack("<I", 5 << 3 | 1 << 1 | 1)[:3] + b"z"
        self.assertEqual(drx._stored(frame), b"zzzzz")

    def test_not_zstd_raises(self):
        with self.assertRaises(drx.DrxError):
            drx.zstd_decompress(b"nope")


class ProtobufTest(unittest.TestCase):
    def test_fields_round_trip(self):
        msg = drx.encode([(1, 0, 300), (2, 2, b"text"), (3, 5, struct.pack("<f", 1.5)),
                          (4, 1, struct.pack("<d", 2.5)), (2, 2, b"")])
        fs = drx.fields(msg)
        self.assertEqual([f[0] for f in fs], [1, 2, 3, 4, 2])
        self.assertEqual(fs[0][2], 300)
        self.assertEqual(drx.encode(fs), msg)

    def test_garbage_raises(self):
        for bad in (b"\x0a\x05ab", b"\x00\x01", b"\x0b"):
            with self.assertRaises(drx.DrxError):
                drx.fields(bad)


class PatchTest(unittest.TestCase):
    def setUp(self):
        self.body = body(
            node("CST >", ofx={"doInvOOTF": 1, "inputColorSpace": "REC2020_COLORSPACE",
                               "inputGamma": "GAMMA_REC2100_HLG_EOTF"}),
            node("Balance", values={drx.GAIN[0]: 0.838}),
            node("Saturation", values={drx.SATURATION: 1.34}),
            node("Look", values={drx.LUT_KIND: 6, drx.LUT_PATH: "Vendor/Look.cube"}))

    def by_label(self, b):
        return {n["label"]: n for n in drx.nodes(b)}

    def test_nodes_reads_values_and_ofx(self):
        n = self.by_label(self.body)
        self.assertEqual(list(n), ["CST >", "Balance", "Saturation", "Look"])
        self.assertEqual(n["CST >"]["plugin"], drx.CST_PLUGIN)
        self.assertEqual(n["CST >"]["ofx"]["inputGamma"], "GAMMA_REC2100_HLG_EOTF")
        self.assertEqual(n["CST >"]["ofx"]["doInvOOTF"], 1)
        self.assertAlmostEqual(n["Balance"]["values"][drx.GAIN[0]], 0.838, places=5)
        self.assertEqual(n["Look"]["values"], {drx.LUT_KIND: 6, drx.LUT_PATH: "Vendor/Look.cube"})

    def test_set_ofx_changes_only_the_named_parameters(self):
        out = drx.set_ofx(self.body, "CST >", {"inputColorSpace": "REC709_COLORSPACE",
                                              "inputGamma": "TWOPOINTFOUR_GAMMA", "doInvOOTF": 0})
        n = self.by_label(out)
        self.assertEqual(n["CST >"]["ofx"], {"doInvOOTF": 0, "inputColorSpace": "REC709_COLORSPACE",
                                           "inputGamma": "TWOPOINTFOUR_GAMMA"})
        self.assertEqual(n["Balance"], self.by_label(self.body)["Balance"])
        self.assertEqual(len(drx.fields(out)), 2)           # the rest of the message survives
        self.assertNotEqual(len(out), len(self.body))       # enclosing lengths were recomputed

    def test_set_ofx_unknown_parameter_or_node_raises(self):
        with self.assertRaises(drx.DrxError):
            drx.set_ofx(self.body, "CST >", {"noSuchParam": 1})
        with self.assertRaises(drx.DrxError):
            drx.set_ofx(self.body, "Nope", {"inputGamma": "X"})

    def test_set_values_changes_adds_and_removes(self):
        out = drx.set_values(self.body, "Balance", dict(zip(drx.OFFSET, (0.1, 0.0, -0.1))))
        v = self.by_label(out)["Balance"]["values"]
        self.assertAlmostEqual(v[drx.GAIN[0]], 0.838, places=5)
        self.assertAlmostEqual(v[drx.OFFSET[0]], 0.1, places=5)
        self.assertAlmostEqual(v[drx.OFFSET[2]], -0.1, places=5)
        out = drx.set_values(out, "Saturation", {drx.SATURATION: 1.6})
        self.assertAlmostEqual(self.by_label(out)["Saturation"]["values"][drx.SATURATION], 1.6, places=5)
        out = drx.set_values(out, "Look", {drx.LUT_KIND: None, drx.LUT_PATH: None})
        self.assertEqual(self.by_label(out)["Look"]["values"], {})

    def test_set_values_needs_a_node_with_corrections(self):
        with self.assertRaises(drx.DrxError):
            drx.set_values(self.body, "CST >", {drx.SATURATION: 1.0})


class FileTest(unittest.TestCase):
    TEXT = ('<?xml version="1.0"?>\n<Gallery::GyStill>\n <SrcHint>My_Timeline_v3</SrcHint>\n'
            ' <GalleryPath>/Users/someone/Movies/.gallery</GalleryPath>\n'
            ' <pClipFullVer><Body>{clip}</Body></pClipFullVer>\n'
            ' <pTrackVer><Body>{track}</Body></pTrackVer>\n'
            ' <Vsr><Buffer>ffd8ffe0</Buffer></Vsr>\n <ClipThumbnails>0a0b</ClipThumbnails>\n'
            '</Gallery::GyStill>\n')

    def text(self, b):
        hexed = (bytes([drx.FLAG]) + drx.zstd_store(b)).hex()
        return self.TEXT.format(clip=hexed, track="81aa")

    def test_read_and_write_the_first_body_only(self):
        b = body(node("Balance", values={drx.GAIN[0]: 1.0}))
        text = self.text(b)
        self.assertEqual(drx.read_body(text), b)
        b2 = drx.set_values(b, "Balance", {drx.GAIN[0]: 0.5})
        out = drx.write_body(text, b2)
        self.assertEqual(drx.read_body(out), b2)
        self.assertIn("<Body>81aa</Body>", out)             # the track grade is untouched

    def test_unknown_encoding_raises(self):
        with self.assertRaises(drx.DrxError):
            drx.read_body("<Body>00ff</Body>")
        with self.assertRaises(drx.DrxError):
            drx.read_body("<x/>")

    def test_scrub_removes_what_identifies_a_project(self):
        out = drx.scrub(self.text(body()))
        self.assertNotIn("My_Timeline", out)
        self.assertNotIn("someone", out)
        self.assertNotIn("ffd8", out)
        self.assertNotIn("0a0b", out)


class TemplateTest(unittest.TestCase):
    """The shipped template: the six-node chain, no LUT, nothing from the project it came from."""

    def setUp(self):
        self.text = TEMPLATE.read_text()
        self.nodes = {n["index"]: n for n in drx.nodes(drx.read_body(self.text))}

    def test_readable_without_a_zstd_library(self):
        import re
        raw = bytes.fromhex(re.search(r"<Body>([0-9a-f]+)</Body>", self.text).group(1))
        self.assertIsNotNone(drx._stored(raw[1:]))

    def test_chain_and_labels(self):
        labels = [self.nodes[i]["label"] for i in sorted(self.nodes)]
        self.assertEqual(labels, ["CST >", "Balance", "Contrast", "Saturation", "Look", "< CST"])

    def test_transforms(self):
        first, last = self.nodes[1], self.nodes[6]
        self.assertEqual(first["plugin"], drx.CST_PLUGIN)
        self.assertEqual((first["ofx"]["outputColorSpace"], first["ofx"]["outputGamma"]),
                         ("DWG_COLORSPACE", "DAV_INTER_OETF_GAMMA"))
        self.assertEqual((last["ofx"]["inputColorSpace"], last["ofx"]["inputGamma"]),
                         ("DWG_COLORSPACE", "DAV_INTER_OETF_GAMMA"))
        self.assertEqual((last["ofx"]["outputColorSpace"], last["ofx"]["outputGamma"]),
                         ("REC709_COLORSPACE", "TWOPOINTFOUR_GAMMA"))
        self.assertEqual(last["ofx"]["doFwdOOTF"], 1)

    def test_values_match_the_look_file(self):
        bal = self.nodes[2]["values"]
        for ids, name in ((drx.LIFT, "lift"), (drx.GAIN, "gain"), (drx.GAMMA, "gamma")):
            for pid in ids:
                self.assertAlmostEqual(bal[pid], LOOK["balance"][name], places=5)
        self.assertAlmostEqual(self.nodes[3]["values"][drx.CONTRAST], LOOK["contrast"], places=5)
        self.assertAlmostEqual(self.nodes[3]["values"][drx.PIVOT], LOOK["pivot"], places=5)
        self.assertAlmostEqual(self.nodes[4]["values"][drx.SATURATION], LOOK["saturation"], places=5)

    def test_no_lut_and_nothing_personal(self):
        self.assertEqual(self.nodes[5]["values"], {})
        self.assertNotIn(".cube", self.text)
        self.assertNotIn("/Users/", self.text)
        self.assertIn("<SrcHint>template</SrcHint>", self.text)
        self.assertIn("<Buffer/>", self.text)
        self.assertIn("<ClipThumbnails/>", self.text)
        self.assertLess(len(self.text), 12000)


if __name__ == "__main__":
    unittest.main()
