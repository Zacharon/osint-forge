"""Evidence linking helpers."""

from __future__ import annotations

from typing import Any


def evidence_linker_tool(raw_findings: list[dict[str, Any]], source_clusters: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    clusters_by_item: dict[str, list[Any]] = {}
    for cluster in source_clusters or []:
        for clustered_id in dict.fromkeys(cluster.get("item_ids", [])):
            clusters_by_item.setdefault(clustered_id, []).append(cluster.get("cluster_id"))
    links = []
    for item in raw_findings:
        item_id = str(item.get("id", ""))
        links.append(
            {
                "claim_id": item_id,
                "evidence_ids": [item_id] if item_id else [],
                "source_cluster_ids": clusters_by_item.get(item_id, []),
            }
        )
    return {"evidence_links": links}
