"""VEIL-487 pins the flow and local-page v1 contracts for clean wheel installs."""

import json
from pathlib import Path

import pytest

from pseudogate import flow_api, local_page

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "studio-v1.json").read_text())


def test_v1_contracts_and_assets_match_the_compatibility_fixture():
    flow = FIXTURE["flow"]
    page = FIXTURE["local_page"]
    flow_api.require_compatibility(flow["version"], flow["capabilities"])
    local_page.require_compatibility(page["version"], page["capabilities"])
    assert flow_api.API_VERSION == flow["version"]
    assert local_page.API_VERSION == page["version"]
    for name in page["assets"]:
        content, media_type = local_page.shared_asset(name)
        assert content and media_type in {"text/javascript", "text/css"}


def test_v1_contracts_refuse_future_requirements():
    with pytest.raises(flow_api.FlowError, match="flow API v1"):
        flow_api.require_compatibility(FIXTURE["flow"]["version"] + 1, FIXTURE["flow"]["capabilities"])
    with pytest.raises(local_page.LocalPageCompatibilityError, match="local page API v1"):
        local_page.serve_local(version=FIXTURE["local_page"]["version"], capabilities=["future_capability"])
