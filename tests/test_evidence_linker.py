import unittest

from osint_forge.analytics.evidence_linker import evidence_linker_tool


class EvidenceLinkerTests(unittest.TestCase):
    def test_a_claim_cites_only_the_cluster_its_evidence_is_in(self) -> None:
        clusters = [{"cluster_id": "cluster-1", "item_ids": ["a", "c", "a"]}, {"cluster_id": "cluster-2", "item_ids": ["b"]}]
        links = evidence_linker_tool([{"id": "a"}, {"id": "b"}, {"text": "no id"}], clusters)["evidence_links"]
        self.assertEqual([link["source_cluster_ids"] for link in links], [["cluster-1"], ["cluster-2"], []])


if __name__ == "__main__":
    unittest.main()
