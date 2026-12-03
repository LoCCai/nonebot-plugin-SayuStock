from __future__ import annotations

import re
import sys
from pathlib import Path
from dataclasses import dataclass

import pytest
from fastapi import FastAPI, Request, HTTPException
from fastapi.testclient import TestClient

from nonebot_plugin_sayustock import config
from nonebot_plugin_sayustock.web import ROUTER_PREFIX, host as host_module, get_router, mount_webui
from nonebot_plugin_sayustock.web.api import PLUGIN_PREFIX
from nonebot_plugin_sayustock.runtime import Runtime, set_runtime
from nonebot_plugin_sayustock.web.host import HostDependencies
from nonebot_plugin_sayustock.services.market import MarketService


@dataclass
class HostAccount:
    qq: str


async def require_membership(request: Request) -> HostAccount:
    qq = request.headers.get("x-test-account", "").strip()
    if not qq:
        raise HTTPException(status_code=401, detail="QWeb membership required")
    return HostAccount(qq=qq)


async def admin_account(request: Request) -> HostAccount:
    account = await require_membership(request)
    if request.headers.get("x-test-admin") != "1":
        raise HTTPException(status_code=403, detail="QWeb admin required")
    return account


async def csrf_protected(request: Request) -> None:
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        if request.headers.get("x-csrf-token") != "csrf-ok":
            raise HTTPException(status_code=403, detail="bad csrf")


FAKE_HOST = HostDependencies(
    require_membership=require_membership,
    admin_account=admin_account,
    csrf_protected=csrf_protected,
)


@pytest.fixture
def client(fake_market, monkeypatch):
    monkeypatch.setenv("SAYUSTOCK_RENDER_ENABLED", "false")
    config.load_config(force=True)
    set_runtime(Runtime(market=MarketService()))
    app = FastAPI()
    app.include_router(get_router(FAKE_HOST))
    yield TestClient(app)
    set_runtime(None)


def headers(user: str = "alice", *, csrf: bool = True, admin: bool = False) -> dict[str, str]:
    values = {"X-Test-Account": user}
    if csrf:
        values["X-CSRF-Token"] = "csrf-ok"
    if admin:
        values["X-Test-Admin"] = "1"
    return values


def test_no_host_is_unavailable(client, monkeypatch):
    monkeypatch.setattr(host_module, "load_host_dependencies", lambda: None)
    from nonebot_plugin_sayustock.web import api

    monkeypatch.setattr(api, "load_host_dependencies", lambda: None)
    app = FastAPI()
    app.include_router(get_router())
    response = TestClient(app).get(f"{ROUTER_PREFIX}/api/overview")
    assert response.status_code == 503
    assert "QWeb" in response.json()["detail"]


def test_membership_is_required(client):
    assert client.get(f"{ROUTER_PREFIX}/api/health").status_code == 401
    response = client.get(f"{ROUTER_PREFIX}/api/health", headers=headers())
    assert response.status_code == 200
    assert response.json()["ok"] is True


@pytest.mark.parametrize("spa_first", [True, False])
def test_qweb_mount_preserves_spa_navigation_and_protected_plugin(spa_first, tmp_path, monkeypatch):
    frontend = pytest.importorskip("src.qi_web.frontend")
    dist = tmp_path / "web" / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("<html>QWeb SPA</html>", encoding="utf-8")
    monkeypatch.setattr(frontend, "FRONTEND_CANONICAL_DIRECTORY", dist)
    app = FastAPI()
    if spa_first:
        frontend.mount_frontend(app, dist)
    assert mount_webui(app, FAKE_HOST)
    if not spa_first:
        frontend.mount_frontend(app, dist)
    client = TestClient(app)
    for path in (ROUTER_PREFIX, ROUTER_PREFIX + "/"):
        response = client.get(path, headers={"Accept": "text/html"}, follow_redirects=False)
        assert response.status_code == 200 and "QWeb SPA" in response.text
    assert client.get(PLUGIN_PREFIX + "/").status_code == 401
    page = client.get(PLUGIN_PREFIX + "/", headers=headers())
    assert page.status_code == 200 and "QWeb SPA" not in page.text
    for prefix in (ROUTER_PREFIX, PLUGIN_PREFIX):
        assert client.get(prefix + "/api/health").status_code == 401
        assert client.get(prefix + "/api/health", headers=headers()).json()["ok"]
        assert client.post(prefix + "/api/command", headers=headers(csrf=False), json={"text": "股票"}).status_code == 403
        embed = client.get(prefix + "/embed", headers=headers(), follow_redirects=False)
        assert embed.headers["location"] == PLUGIN_PREFIX + "/?embed=1"


def test_standalone_mount_keeps_legacy_page(monkeypatch):
    monkeypatch.setitem(sys.modules, "src.qi_web.plugin_pages", None)
    app = FastAPI()
    assert mount_webui(app, FAKE_HOST)
    client = TestClient(app)
    for prefix in (ROUTER_PREFIX, PLUGIN_PREFIX):
        assert client.get(prefix, follow_redirects=False).status_code == 401
        root = client.get(prefix, headers=headers(), follow_redirects=False)
        assert root.headers["location"] == prefix + "/"
        assert client.get(prefix + "/", headers=headers()).status_code == 200


def test_overview_quote_and_page(client):
    overview = client.get(f"{ROUTER_PREFIX}/api/overview", headers=headers())
    assert overview.status_code == 200
    assert overview.json()["data"]["indices"]
    mood = client.get(overview.json()["mood_image"], headers=headers())
    assert mood.status_code == 200 and mood.content.startswith(b"\x89PNG")
    assert client.get(f"{ROUTER_PREFIX}/api/mood/12", headers=headers()).status_code == 404
    assert overview.json()["breadth_svg"].count("data-band=") == 13
    assert len(overview.json()["data"]["breadth"]["counts"]) == 13
    quote = client.get(f"{ROUTER_PREFIX}/api/quote?q=贵州茅台", headers=headers())
    assert quote.status_code == 200
    assert quote.json()["data"]["name"] == "贵州茅台"
    page = client.get(f"{ROUTER_PREFIX}/", headers=headers())
    assert page.status_code == 200
    assert "SAYUSTOCK_WEB_TOKEN" not in page.text
    assert "llm-base" not in page.text


def test_chart_html_and_command_write_need_csrf(client):
    chart = client.get(
        f"{ROUTER_PREFIX}/api/chart/html?type=kline&q=贵州茅台&period=日k",
        headers=headers(),
    )
    assert chart.status_code == 200
    assert "<html" in chart.text
    blocked = client.post(f"{ROUTER_PREFIX}/api/command", headers=headers(csrf=False), json={"text": "大盘概览"})
    assert blocked.status_code == 403
    command = client.post(
        f"{ROUTER_PREFIX}/api/command",
        headers=headers(),
        json={"text": "大盘概览"},
    )
    assert command.status_code == 200
    assert "大盘概览" in command.json()["text"]
    assert command.json()["artifacts"]


def test_help_aliases_return_menu_url(client):
    for alias in ("/股票", "/股票菜单", "/股票帮助"):
        response = client.post(
            f"{ROUTER_PREFIX}/api/command",
            headers=headers(),
            json={"text": alias},
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["ok"] is True
        assert payload["text"] == "股票菜单"
        assert payload["structured"]["menu_url"] == "/qweb/features/sayustock"
        assert payload["image"] is None
        assert payload["artifacts"] == []


def test_private_artifacts_are_owner_only(client):
    forged = headers("alice")
    forged.update({"X-QWeb-User": "bob", "X-QWeb-Admin": "1", "X-QWeb-Session": "forged"})
    command = client.post(f"{ROUTER_PREFIX}/api/command", headers=forged, json={"text": "大盘概览"})
    assert command.status_code == 200
    artifact = command.json()["artifacts"][0]
    artifact_url = artifact["url"]

    owner_view = client.get(artifact_url, headers=headers("alice"))
    assert owner_view.status_code == 200
    assert "sandbox" in owner_view.headers["content-security-policy"]
    assert owner_view.headers["content-disposition"] == "inline"

    assert client.get(artifact_url, headers=headers("bob")).status_code == 404
    bob_list = client.get(f"{ROUTER_PREFIX}/api/artifacts", headers=headers("bob"))
    assert all(item["owner"] == "bob" for item in bob_list.json()["items"])
    alice_list = client.get(f"{ROUTER_PREFIX}/api/artifacts", headers=headers("alice"))
    assert any(item["id"] == artifact["id"] for item in alice_list.json()["items"])


def test_watchlist_post_and_delete_require_csrf(client):
    blocked = client.post(f"{ROUTER_PREFIX}/api/watchlist", headers=headers(csrf=False), json={"query": "600519"})
    assert blocked.status_code == 403
    added = client.post(f"{ROUTER_PREFIX}/api/watchlist", headers=headers(), json={"query": "600519"})
    assert added.status_code == 200
    removed = client.delete(f"{ROUTER_PREFIX}/api/watchlist/600519", headers=headers(csrf=False))
    assert removed.status_code == 403
    removed = client.delete(f"{ROUTER_PREFIX}/api/watchlist/600519", headers=headers())
    assert removed.status_code == 200


def test_qweb_manifest_requires_host_admin_not_forged_header(client):
    no_admin = client.get(
        f"{ROUTER_PREFIX}/api/qweb/manifest",
        headers={**headers(), "X-QWeb-Admin": "1"},
    )
    assert no_admin.status_code == 403
    manifest = client.get(f"{ROUTER_PREFIX}/api/qweb/manifest", headers=headers(admin=True))
    assert manifest.status_code == 200
    payload = manifest.json()
    assert payload["schema"] == "qweb.plugin.v1"
    assert payload["auth"]["identity"] == "account.qq"
    assert payload["auth"]["csrf_header"] == "X-CSRF-Token"
    assert payload["chat"]["endpoint"] == "/qweb/chat"
    assert "llm.chat" not in payload["capabilities"]


def test_qweb_tool_execution_uses_account_and_confirmation(client):
    tools = client.get(f"{ROUTER_PREFIX}/api/qweb/tools", headers=headers())
    assert tools.status_code == 200
    names = {item["name"] for item in tools.json()["tools"]}
    assert "sayustock_quote" in names

    quote = client.post(
        f"{ROUTER_PREFIX}/api/qweb/tools/sayustock_quote",
        headers={**headers(), "X-QWeb-User": "bob"},
        json={"arguments": {"query": "贵州茅台"}},
    )
    assert quote.status_code == 200
    assert "贵州茅台" in quote.json()["text"]

    unconfirmed = client.post(
        f"{ROUTER_PREFIX}/api/qweb/tools/sayustock_watchlist_add",
        headers=headers("alice"),
        json={"arguments": {"query": "600519"}},
    )
    assert unconfirmed.status_code == 409
    confirmed = client.post(
        f"{ROUTER_PREFIX}/api/qweb/tools/sayustock_watchlist_add",
        headers=headers("alice"),
        json={"arguments": {"query": "600519"}, "confirmed": True},
    )
    assert confirmed.status_code == 200


def test_plugin_owned_chat_and_config_routes_are_gone(client):
    assert client.post(f"{ROUTER_PREFIX}/api/chat", headers=headers(), json={"message": "大盘"}).status_code == 404
    assert client.get(f"{ROUTER_PREFIX}/api/config", headers=headers()).status_code == 404
    assert client.post(f"{ROUTER_PREFIX}/api/config", headers=headers(), json={}).status_code == 404


WEB_ROOT = Path(__file__).resolve().parent.parent / "nonebot_plugin_sayustock" / "web"


def test_stock_page_covers_every_command_intent_and_period(client):
    page = client.get(f"{ROUTER_PREFIX}/", headers=headers())
    assert page.status_code == 200
    text = page.text
    intents = {
        "help",
        "overview",
        "stock",
        "compare",
        "sector",
        "technical",
        "screen",
        "news",
        "financial",
        "valuation",
        "rank",
        "add",
        "remove",
        "mine",
        "clear",
        "report",
    }
    rendered = set(re.findall(r'data-command-intent="([a-z]+)"', text))
    assert rendered == intents
    assert re.findall(r'data-heatmap="([^"]+)"', text) == ["A股", "港股", "美股"]
    for field in ("feature-search", "feature-category", "feature-choices", "feature-argument", "feature-confirm"):
        assert f'id="{field}"' in text
    for period in ("5k", "15k", "30k", "60k", "日k", "周k", "月k", "季k", "半年k", "年k"):
        assert f'value="{period}"' in text
    for day in ("1", "2", "3", "4", "5"):
        assert f'<option value="{day}">' in text
    assert 'id="preview-dialog"' in text
    assert 'data-chart-preview="overview:html"' in text
    assert 'data-chart-preview="overview:png"' in text
    assert 'target="_blank"' not in text
    assert "window.open" not in text


def test_theme_is_loaded_synchronously_and_uses_host_tokens(client):
    page = client.get(f"{ROUTER_PREFIX}/", headers=headers())
    text = page.text
    theme = '<script src="static/qweb-theme.js"></script>'
    assert theme in text
    assert text.index(theme) < text.index("static/style.css")
    assert '<script src="static/qweb-theme.js" async' not in text
    assert '<script src="static/qweb-theme.js" defer' not in text

    css = (WEB_ROOT / "static" / "style.css").read_text(encoding="utf-8")
    for token in (
        "--ink",
        "--muted",
        "--surface",
        "--surface-soft",
        "--brand",
        "--on-brand",
        "--line",
        "--canvas",
        "--good",
        "--danger",
    ):
        assert f"var({token}" in css
    assert "var(--app-bg" in css
    assert "var(--coral" in css
    assert "var(--green" in css
    assert "#080d18" not in css
    assert "#0a1020" not in css


def test_stock_js_has_command_parity_and_never_coerces_missing_numbers(client):
    script = client.get(f"{ROUTER_PREFIX}/static/app.js", headers=headers())
    assert script.status_code == 200
    assert "application/javascript" in script.headers["content-type"]
    source = script.text
    assert 'api("/sector?"' in source
    sector = client.get(f"{ROUTER_PREFIX}/api/sector?kind=concept&falling=true", headers=headers())
    assert sector.status_code == 200
    assert "fall_name" in sector.json()["data"]["rows"][0]
    for command in (
        "大盘概览",
        "自动选股",
        "资金排行",
        "股票资讯",
        "个股",
        "对比个股",
        "技术分析",
        "财务",
        "估值",
        "添加自选",
        "删除自选",
        "我的自选",
        "清空自选",
        "股票报告",
    ):
        assert command in source
    assert "/command" in source
    assert "/qweb/api/v1/auth/session" in source
    assert "X-CSRF-Token" in source
    assert "Number.isFinite" in source
    assert "window.open" not in source
    assert 'target = "_blank"' not in source
    assert "?? 0" not in source
    assert "|| 0" not in source
    assert "page_url" not in source


def test_qweb_theme_bridge_assets_are_served(client):
    theme = client.get(f"{ROUTER_PREFIX}/static/qweb-theme.js", headers=headers())
    assert theme.status_code == 200
    assert "javascript" in theme.headers["content-type"]
    source = theme.text
    for name in ("night", "light", "sakura", "aqua"):
        assert name in source
    assert "--app-bg" in source
    assert "--ink" in source


def test_group_web_and_chat_use_same_technical_report(client):
    import asyncio

    from nonebot_plugin_sayustock.features import invoke, lookup
    from nonebot_plugin_sayustock.platform import UnifiedEvent
    from nonebot_plugin_sayustock.qiqi_chat import call

    event = UnifiedEvent(platform="onebot11", bot_id="10", user_id="20", group_id="30", text="")
    group = asyncio.run(invoke(lookup("技术分析"), "600519", event))
    reply = client.post(f"{ROUTER_PREFIX}/api/features/技术分析", headers=headers("20"), json={"argument": "600519"})
    assert reply.status_code == 200
    for tool, args in (("sayustock_research_feature", {"command": "技术分析", "argument": "600519"}),
                       ("sayustock_technical_analysis", {"query": "600519"})):
        _, data, _ = asyncio.run(call(tool, args, qq="20", thread="thread", is_admin=False, confirmed=False))
        report = data.get("technical_report", data)
        assert report["score"] == reply.json()["structured"]["score"] == group.structured["score"]
        assert report["levels"] == group.structured["levels"]
    assert client.post(f"{ROUTER_PREFIX}/api/features/模拟盘创建", headers=headers("20"), json={}).status_code == 409
