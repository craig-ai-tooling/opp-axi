"""Issue #33: tmhna ("Toyota Material Handling North America") owns the token "toyota"
through its account name. cmd_evidence matched TMNA's calendar events on it, learned
toyota.com as a tmhna domain, and served every TMNA thread as tmhna evidence (16 of 16
signals, 9/19/26). A word another account owns is not evidence for this one."""
import unittest

from opp_axi.cli import (ambiguous_tokens, cal_matches, cover_vocab, explicit_tokens,
                         match_tokens)

IDX = {
    "tmhna": {"account_name": "Toyota Material Handling North America"},
    "toyota": {"account_name": "Toyota North America"},
    "woven": {"account_name": "Woven by Toyota"},
    "ge-healthcare": {"account_name": "GE HealthCare", "aliases": ["GE Healthcare", "GEHC"]},
    "medimpact-healthcare": {"account_name": "MedImpact Healthcare"},
}


def parts(slug):
    d = IDX[slug]
    al = d.get("aliases") or ()
    return (match_tokens(slug, d["account_name"], al), cover_vocab(slug, d["account_name"], al),
            explicit_tokens(slug, al))


def ev(summary, *emails, start="2026-09-18T10:00:00-07:00"):
    return {"summary": summary, "attendees": [{"email": e} for e in emails],
            "start": {"dateTime": start}}


TMNA_CALL = ev("Toyota / Spectro Portworx touchpoint", "eric@toyota.com",
               "pm@tom-is.com", "craig.smith@spectrocloud.com")


class CalMatches(unittest.TestCase):
    def setUp(self):
        self.amb = ambiguous_tokens(IDX)

    def run_for(self, slug, events, doms=()):
        toks, vocab, expl = parts(slug)
        return cal_matches(events, toks, vocab, expl, set(doms), self.amb)

    def test_toyota_is_ambiguous(self):
        self.assertIn("toyota", self.amb)

    def test_tmna_call_is_not_tmhna_evidence_and_teaches_nothing(self):
        rows, doms = self.run_for("tmhna", [TMNA_CALL], {"tmhna.com"})
        self.assertEqual(rows, [])
        self.assertEqual(doms, {"tmhna.com"})

    def test_tmna_call_is_not_woven_evidence(self):
        rows, doms = self.run_for("woven", [TMNA_CALL])
        self.assertEqual(rows, [])
        self.assertNotIn("toyota.com", doms)

    def test_toyota_still_owns_its_own_call(self):
        rows, doms = self.run_for("toyota", [TMNA_CALL])
        self.assertEqual(len(rows), 1)
        self.assertIn("toyota.com", doms)

    def test_tmhna_still_matches_its_own_domain_and_name(self):
        rows, doms = self.run_for("tmhna", [
            ev("Weekly sync", "adam@tmhna.com"),
            ev("Material Handling PaletteAI review", "someone@gmail.com")])
        self.assertEqual(len(rows), 2)
        self.assertIn("tmhna.com", doms)

    def test_declared_slug_word_still_carries_a_domain(self):
        """ge-healthcare's only domain hit on gehealthcare.com is "healthcare", which
        MedImpact also owns. The slug declares it, so GE keeps the match."""
        rows, doms = self.run_for("ge-healthcare", [ev("sync", "x@gehealthcare.com")])
        self.assertEqual(len(rows), 1)
        rows, _ = self.run_for("medimpact-healthcare", [ev("sync", "x@gehealthcare.com")])
        self.assertEqual(rows, [])


if __name__ == "__main__":
    unittest.main()
