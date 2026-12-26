import unittest
from unittest import mock

from osint_forge.analytics import source_ancestry


def _item(item_id: str, text: str, domain: str, **extra: str) -> dict[str, str]:
    return {"id": item_id, "text": text, "url": f"https://{domain}/{item_id}", "publisher": domain, **extra}


class SourceAncestryTests(unittest.TestCase):
    def test_groups_copies_and_scores_each_cluster_from_its_own_links(self) -> None:
        copy = "port crews report a long cargo delay after the storm"
        result = source_ancestry.analyze_source_ancestry(
            [
                _item("a", copy, "one.example"),
                _item("b", "grain permits were renewed for the northern route today", "two.example"),
                _item("c", copy, "three.example"),
            ]
        )

        self.assertEqual([cluster["item_ids"] for cluster in result["source_clusters"]], [["a", "c"], ["b"]])
        self.assertEqual(len(result["ancestry_links"]), 3)
        explanation = result["source_clusters"][0]["independence_explanation"]
        self.assertEqual(explanation["relationship_counts"], {"near_duplicate": 1})
        self.assertEqual(explanation["average_dependency"], 0.8)

    def test_each_text_is_split_once_however_many_pairs_there_are(self) -> None:
        items = [_item(f"i{n}", f"report number {n} about port cargo", f"site{n}.example") for n in range(12)]
        with mock.patch.object(source_ancestry, "token_ngrams", wraps=source_ancestry.token_ngrams) as split:
            source_ancestry.analyze_source_ancestry(items)
        self.assertEqual(split.call_count, len(items))


if __name__ == "__main__":
    unittest.main()
