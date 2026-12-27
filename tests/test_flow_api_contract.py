"""VEIL-487 requires versioned offline flow exports and a fail-closed preflight."""

from pathlib import Path

import pytest

from pseudogate import flow_api
from pseudogate.flow import FlowError

SHOP = Path(__file__).parent / "fixtures" / "flow" / "manifest.json"


def test_v1_preflight_and_graph_use_the_existing_shop_manifest():
    flow_api.require_compatibility(1, ("manifest", "labels", "graph", "all_columns", "not_followed"))
    manifest = flow_api.read_manifest(SHOP)
    labels = flow_api.dbt_docs(manifest).labels
    result = flow_api.graph(flow_api.follow(manifest, labels))
    assert result["version"] == 1
    assert len(result["nodes"]) == 8
    assert "model.shop_demo.ai_customer_contacts" in result["columns"]
    assert result["not_followed"] == []


@pytest.mark.parametrize("version", [0, 2, True, "1"])
def test_incompatible_version_is_refused(version):
    with pytest.raises(FlowError, match="flow API v1"):
        flow_api.require_compatibility(version, ("graph",))


def test_missing_capability_is_refused():
    with pytest.raises(FlowError, match="required flow API v1 capabilities"):
        flow_api.require_compatibility(1, ("graph", "future_capability"))
