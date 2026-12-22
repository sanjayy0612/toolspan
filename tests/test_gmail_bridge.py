import asyncio

import pytest

from benchmarks.gmail_bridge import verify


def test_gmail_bridge_checks_both_paths_and_ignores_unrelated_labels():
    async def labels(names):
        assert names == ["INBOX", "UNREAD"]
        return {"labels": [{"name": name} for name in [*names, "user-created"]]}

    assert asyncio.run(verify(labels)) == {
        "direct_verified": True,
        "workflow_verified": True,
        "connector_calls": 2,
    }


def test_gmail_bridge_requires_matching_system_labels():
    async def incomplete(_names):
        return {"labels": [{"name": "INBOX"}]}

    with pytest.raises(RuntimeError, match="did not verify"):
        asyncio.run(verify(incomplete))
