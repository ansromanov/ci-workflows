import os
import sys
import unittest
import unittest.mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
from source_provenance import findings  # noqa: E402


class FindingsTest(unittest.TestCase):
    def hit(self, text):
        return findings({"title": text})

    def test_claims_are_caught(self):
        for text in [
            "Ported from TuxGuitar's tablature importer",
            "feat: port of the Ardour fader curve",
            "Based on the source of Guitarix",
            "translated from lmms (C++ to Rust)",
            "This is derived from the audacity code",
            "adapted from lsp-plugins compressor",
            "rubberband-based stretcher, copied from rubberband",
            "Ported from fftw3 plan code",
            "based on v2.0 of the Ardour6 meter code",
            "a straight copy of Ardour's meter code",
            "ported from Surge's filter code",
        ]:
            self.assertTrue(self.hit(text), text)

    def test_plain_mentions_pass(self):
        for text in [
            "fix: import files that TuxGuitar exports",
            "docs: compare with Ardour behaviour as a user",
            "feat: based on the GP8 file format spec",
            "fix: a surge in load based on the queue depth",
            "feat: vital signs panel, ported from the old layout",
            "uses the fftw3 binding crate",
        ]:
            self.assertFalse(self.hit(text), text)

    def test_ambiguous_names_need_a_project_word(self):
        self.assertTrue(self.hit("based on Surge XT source"))
        self.assertTrue(self.hit("ported from Vital code"))
        self.assertFalse(self.hit("ported from the surge handler"))

    def test_every_field_is_scanned(self):
        got = findings({"title": "fix: x", "body": "ok", "commit abc123": "Ported from dexed"})
        self.assertEqual([f[0] for f in got], ["commit abc123"])

    def test_main_skips_without_a_pull_request(self):
        import source_provenance

        env = {"GITHUB_REPOSITORY": "o/r"}
        with unittest.mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(source_provenance.main(), 0)

    def test_extra_names(self):
        self.assertTrue(findings({"title": "port of foobar"}, names=["foobar"]))


if __name__ == "__main__":
    unittest.main()
