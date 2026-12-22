from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from group_agent.automation import AutomationStore
from group_agent.automation.decisions import MODEL, parse_result
from group_agent.automation.inference import Pool, Roles
from group_agent.config import ModelSpec


def response(p):
    return {
        "answers": {"push": {"noul": p, "confidence": 0.95}},
        "usage": {"total_input_tokens": 250, "total_output_tokens": 0},
    }


@pytest.mark.parametrize("p", [False, None, 1.01, -1, "0.1", float("nan")])
def test_invalid_scores(p):
    with pytest.raises(ValueError):
        parse_result(response(p))


async def test_decisions_budget_auth_and_unknown(tmp_path, monkeypatch):
    spec = ModelSpec(
        "demo",
        "google-genai",
        MODEL,
        "",
        "UNUSED",
        5,
        0.1,
        0,
        vertex=True,
        api_version="v1beta1",
        location="global",
        price_currency="USD",
        cny_per_unit=7,
    )
    path = tmp_path / "config"
    path.write_text("GOOGLE_CLOUD_PROJECT=test-project")
    cfg = SimpleNamespace(models={"demo": spec}, credentials=path)
    account = Mock()
    with closing(AutomationStore(tmp_path / "auto.db")) as db:
        pool = Pool(db, lambda: cfg, 1, account, decision_adc={"demo": "test"})
        check = AsyncMock()
        roles = Roles(
            pool,
            SimpleNamespace(plugin_id="demo"),
            SimpleNamespace(execution_id="x"),
            check,
            {"judge": "demo"},
            1,
        )
        monkeypatch.setattr(pool.decisions, "_token", lambda *a: "test")
        req = httpx.Request("POST", "https://example.invalid/")
        post = AsyncMock(
            side_effect=[
                httpx.Response(200, request=req, json=response(0.05)),
                httpx.ReadTimeout("test"),
            ]
        )
        monkeypatch.setattr(httpx.AsyncClient, "post", post)
        with pytest.raises(PermissionError):
            await roles.decide("g", "other", "prompt", "text")
        assert await roles.decide("g", "judge", "prompt", "text") == 0.05
        assert post.call_args.kwargs["json"]["questions"]["push"]["type"] == "noul"
        assert post.call_args.args[0].endswith("/projects/test-project/locations/global/decisions")
        assert account.append.call_args.args[0].cost_cny == pytest.approx(0.000175)
        assert pool.today()["held_cny"] == 0
        with pytest.raises(ConnectionError):
            await roles.decide("g", "judge", "prompt", "text")
        assert pool.today()["held_cny"] > 0
        roles.limit = 0
        with pytest.raises(ConnectionError):
            await roles.decide("g", "judge", "prompt", "text")
        roles.limit = 1
        check.side_effect = [None, PermissionError("revoked")]
        with pytest.raises(PermissionError):
            await roles.decide("g", "judge", "prompt", "text")
        assert post.await_count == pool.today()["requests"] == 2
