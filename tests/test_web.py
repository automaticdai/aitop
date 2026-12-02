import json
import platform
import re
import shutil
import socket
import subprocess
import time

import httpx
import pytest
from starlette.testclient import TestClient

from aitop import web as web_module
from aitop.config import (API_KEY_PROVIDERS, REGIONAL_PROVIDERS, Config, ProviderConfig,
                          WebLayout, load_config, provider_api_key)
from aitop.models import Balance, Quota, QuotaGroup, Spend, UsageSnapshot
from aitop.web import (
    INDEX_HTML,
    SnapshotStore,
    WebServer,
    build_app,
    is_wsl,
    mask_api_key,
    resolve_host,
    snapshot_to_dict,
)


def test_snapshot_to_dict_serializes_monthly_window():
    # codex-cli's "Monthly limit:" row travels to the web view like any other
    # window; without it the browser card reads "no data" while the TUI shows
    # a bar.
    d = snapshot_to_dict(UsageSnapshot("codex", monthly=Quota(5, 100, "%")))
    assert d["has_data"] is True
    assert d["monthly"]["pct"] == 5.0
    assert d["monthly"]["value"] == "5.0%"


def test_copilot_monthly_groups_render_in_browser():
    import asyncio
    from aitop.providers.mock import MockProvider

    config = Config.defaults()
    config.providers["copilot"].enabled = True
    config.layout.adaptive = True
    snap = asyncio.run(MockProvider("copilot").fetch())
    rendered = _render_in_js(config, [snapshot_to_dict(snap)], "openSettings();")
    assert "GitHub Copilot" in rendered["html"]
    assert "Premium requests" in rendered["html"]
    assert "75.0% left" in rendered["html"]
    assert rendered["html"].count("Unlimited") == 2
    assert "copilot" in rendered["order"]


def test_snapshot_to_dict_serializes_quota_with_pct_and_color():
    snap = UsageSnapshot("claude", daily=Quota(25, 100, "%"))
    d = snapshot_to_dict(snap)
    assert d["provider"] == "claude"
    assert d["display_name"] == "Claude Code"
    assert d["ok"] is True
    assert d["has_data"] is True
    assert d["stale"] is None
    assert d["daily"] == {
        "used": 25,
        "limit": 100,
        "unit": "%",
        "unlimited": False,
        "reset_note": None,
        "reset_countdown": None,
        "pct": 25.0,
        "bar_pct": 25.0,
        "value": "25.0%",
        "remaining_bar_pct": 75.0,
        "remaining_value": "75.0% left",
        "color": "green",
    }


def test_snapshot_to_dict_color_follows_thresholds():
    assert snapshot_to_dict(UsageSnapshot("x", daily=Quota(95, 100, "%")))["daily"]["color"] == "red"
    assert snapshot_to_dict(UsageSnapshot("x", daily=Quota(75, 100, "%")))["daily"]["color"] == "yellow"
    assert snapshot_to_dict(UsageSnapshot("x", daily=Quota(50, 100, "%")))["daily"]["color"] == "green"


@pytest.mark.parametrize("used,limit,width,value,color", [
    (0, 100, 100, "100.0% left", "green"),
    (25, 100, 75, "75.0% left", "green"),
    (70, 100, 30, "30.0% left", "yellow"),
    (90, 100, 10, "10.0% left", "yellow"),
    (95, 100, 5, "5.0% left", "red"),
    (100, 100, 0, "0.0% left", "red"),
    (125, 100, 0, "0.0% left", "red"),
    (-10, 100, 100, "100.0% left", "green"),
    (5, 0, 0, "Remaining unknown", "dim"),
    (5, -1, 0, "Remaining unknown", "dim"),
])
def test_remaining_quota_bounds_and_severity(used, limit, width, value, color):
    q = snapshot_to_dict(UsageSnapshot("claude", daily=Quota(used, limit, "%")))["daily"]
    assert q["remaining_bar_pct"] == width
    assert q["remaining_value"] == value
    assert q["color"] == color
    assert q["used"] == used


def test_remaining_values_cover_units_monthly_and_groups():
    data = snapshot_to_dict(UsageSnapshot(
        "codex", daily=Quota(2.5, 5, "hours"), monthly=Quota(30, 200, "messages"),
        groups=[QuotaGroup("pool", weekly=Quota(6, 100, "%"))],
    ))
    assert data["daily"]["remaining_value"] == "2.5/5 hours left (50.0%)"
    assert data["monthly"]["remaining_value"] == "170/200 messages left (85.0%)"
    assert data["groups"][0]["weekly"]["remaining_bar_pct"] == 94


def test_snapshot_to_dict_empty_snapshot_has_null_fields():
    d = snapshot_to_dict(UsageSnapshot("codex"))
    assert d["daily"] is None
    assert d["weekly"] is None
    assert d["balance"] is None
    assert d["spend"] == []
    assert d["groups"] == []
    assert d["client_info"] is None


def test_snapshot_to_dict_includes_client_info():
    snap = UsageSnapshot(
        "claude", daily=Quota(25, 100, "%"), client_info="Claude Code v2.1.237"
    )
    assert snapshot_to_dict(snap)["client_info"] == "Claude Code v2.1.237"


def test_index_js_renders_client_info():
    assert "s.client_info" in INDEX_HTML
    assert "client-info" in INDEX_HTML


def test_snapshot_to_dict_serializes_spend():
    snap = UsageSnapshot("openrouter", spend=[Spend("today", 1.2, "USD"), Spend("this week", 8.44, "USD")])
    d = snapshot_to_dict(snap)
    assert d["spend"] == [{"label": "today", "amount": 1.2, "currency": "USD"},
                          {"label": "this week", "amount": 8.44, "currency": "USD"}]
    assert d["has_data"] is True


def test_provider_switches_are_toggled_only_by_the_switch():
    # A <label for> (or a label wrapping the input) makes the provider's name
    # a second click target, so brushing the text toggles the provider. The
    # rows must not be labels, and the name must stay attached to the input
    # for assistive tech instead.
    rendered = _render_in_js(Config.defaults(), [], "openSettings();")
    switches = rendered["providerSwitchHtml"]
    assert "<label" not in switches and "for=" not in switches
    for name in ("claude", "openrouter"):
        assert f'<span id="provider-{name}-label">' in switches
        assert f'aria-labelledby="provider-{name}-label"' in switches
    # The same applies to the one sub-option built with this widget.
    assert '<label class="toggle-setting"' not in INDEX_HTML
    assert 'aria-labelledby="show-claude-gpt-label"' in INDEX_HTML


def test_index_js_renders_spend_rows():
    config = Config.defaults()
    config.layout.adaptive = True
    config.providers["openrouter"].enabled = True
    rendered = _render_in_js(config, [snapshot_to_dict(
        UsageSnapshot("openrouter", ok=True, balance=Balance(42.13, "USD"),
                      spend=[Spend("today", 1.2, "USD"), Spend("this month", 31.02, "USD")]))])
    html = rendered["html"]
    assert "42.13 USD" in html
    assert '<div class="spend-label">spend</div>' in html
    assert "today" in html and "1.20 USD" in html
    assert "this month" in html and "31.02 USD" in html
    # No limit means no bar: a spend row must not render one.
    assert html.count("bar-fill") == 0
    assert "no data" not in html


def test_snapshot_to_dict_serializes_balance_and_groups():
    snap = UsageSnapshot(
        "gemini",
        balance=Balance(12.5, "USD"),
        groups=[
            QuotaGroup("Gemini", daily=Quota(3, 10, "messages")),
            QuotaGroup("Claude"),
        ],
    )
    d = snapshot_to_dict(snap)
    assert d["balance"] == {"amount": 12.5, "currency": "USD", "available": True}
    assert d["groups"][0]["label"] == "Gemini"
    assert d["groups"][0]["daily"]["pct"] == 30.0
    assert d["groups"][1]["daily"] is None
    assert d["groups"][1]["weekly"] is None


def test_snapshot_to_dict_falls_back_to_raw_provider_name():
    assert snapshot_to_dict(UsageSnapshot("unknown-provider"))["display_name"] == "unknown-provider"


def test_snapshot_to_dict_includes_stale_error():
    d = snapshot_to_dict(UsageSnapshot("claude", daily=Quota(25, 100, "%")), stale="pty timed out")
    assert d["stale"] == "pty timed out"


def test_store_overwrites_per_provider():
    store = SnapshotStore()
    store.update(UsageSnapshot("claude", daily=Quota(1, 2, "%")))
    store.update(UsageSnapshot("codex", daily=Quota(3, 4, "%")))
    store.update(UsageSnapshot("claude", daily=Quota(9, 10, "%")))
    by_name = {e["provider"]: e for e in store.entries()}
    assert set(by_name) == {"claude", "codex"}
    assert by_name["claude"]["daily"]["used"] == 9


def test_store_keeps_last_good_and_marks_stale_on_failure():
    store = SnapshotStore()
    store.update(UsageSnapshot("claude", daily=Quota(25, 100, "%")))
    store.update(UsageSnapshot("claude", ok=False, error="pty timed out"))
    entries = store.entries()
    assert len(entries) == 1
    e = entries[0]
    assert e["daily"]["pct"] == 25.0
    assert e["ok"] is True
    assert e["stale"] == "pty timed out"


def test_store_first_sighting_failure_keeps_error_snapshot():
    store = SnapshotStore()
    store.update(UsageSnapshot("claude", ok=False, error="token expired"))
    e = store.entries()[0]
    assert e["ok"] is False
    assert e["error"] == "token expired"
    assert e["stale"] is None


def test_api_returns_json_snapshots():
    store = SnapshotStore()
    store.update(UsageSnapshot("claude", daily=Quota(25, 100, "%")))
    client = TestClient(build_app(store))
    resp = client.get("/api/snapshots")
    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data, list)
    assert data[0]["provider"] == "claude"
    assert data[0]["daily"]["pct"] == 25.0


def test_api_reset_countdown_keeps_original_note_and_stale_deadline(monkeypatch):
    from aitop import reset_timer

    monkeypatch.setattr(reset_timer.time, "time", lambda: 4600)
    store = SnapshotStore()
    store.update(UsageSnapshot("claude", fetched_at=1000,
                               daily=Quota(25, 100, "%", "Reset in 2h 30m")))
    store.update(UsageSnapshot("claude", ok=False, error="offline"))
    data = TestClient(build_app(store)).get("/api/snapshots").json()[0]
    assert data["stale"] == "offline"
    assert data["daily"]["reset_note"] == "Reset in 2h 30m"
    assert data["daily"]["reset_countdown"] == "Reset in 1h 30m"


@pytest.mark.parametrize("provider,session_note", [
    ("claude", "Reset in 2h 30m"),
    ("codex", "Reset in 2h 30m"),
    ("gemini", "Reset in 0d 2h 30m"),
])
def test_only_sessions_hide_days_in_both_interfaces(provider, session_note):
    from aitop.render import QuotaDisplay, render_snapshot

    quota = Quota(25, 100, "%", "Reset in 2h 30m")
    snap = UsageSnapshot(provider, daily=quota, weekly=quota, monthly=quota,
                         groups=[QuotaGroup("pool", daily=quota)])
    data = snapshot_to_dict(snap)
    assert data["daily"]["reset_countdown"] == session_note
    assert data["weekly"]["reset_countdown"] == "Reset in 0d 2h 30m"
    assert data["monthly"]["reset_countdown"] == "Reset in 0d 2h 30m"
    assert data["groups"][0]["daily"]["reset_countdown"] == "Reset in 0d 2h 30m"
    text = render_snapshot(snap, display=QuotaDisplay(True, True))
    assert text.count("Reset in 0d 2h 30m") == (4 if provider == "gemini" else 3)
    assert session_note in text


def test_index_serves_html():
    client = TestClient(build_app(SnapshotStore()))
    resp = client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "aitop" in resp.text
    assert '<h2 id="settings-title">Menu</h2>' in resp.text
    assert 'value="config"' not in resp.text
    assert 'id="reset-layout"' not in resp.text
    assert 'href="https://github.com/automaticdai/aitop"' in resp.text
    assert "By automaticdai" in resp.text
    assert f'v{web_module.__version__}</span>' in resp.text


def test_favicon_is_served_and_linked_from_dashboard():
    from xml.etree import ElementTree

    client = TestClient(build_app(SnapshotStore()))
    response = client.get("/favicon.svg?v=usage-bars")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/svg+xml"
    assert ElementTree.fromstring(response.text).tag == "{http://www.w3.org/2000/svg}svg"
    assert '<link rel="icon" type="image/svg+xml" href="/favicon.svg?v=usage-bars">' in client.get("/").text


def _account_settings():
    return {**{name + "_api_key_configured": bool(provider_api_key(name, None)) for name in API_KEY_PROVIDERS},
            **{name + "_api_key_masked": mask_api_key(provider_api_key(name, None)) for name in API_KEY_PROVIDERS},
            **{name + "_region": "global" for name in REGIONAL_PROVIDERS}}


def _page_config(client):
    html = client.get("/").text
    return json.loads(re.search(r"const CONFIG = (.*);", html).group(1))


def _fixed_config():
    config = Config.defaults()
    config.refresh_interval_s = 7.5
    config.layout.rows = 2
    config.layout.columns = 3
    config.web.layout = WebLayout("custom", 2, 3)
    config.providers["claude"].position = (2, 3)
    config.providers["codex"].position = (1, 2)
    config.providers["gemini"].position = (-1, -1)
    config.providers["deepseek"].position = (2, 3)  # collision: Claude wins
    return config


def test_web_fixed_layout_filters_and_orders_snapshots():
    store = SnapshotStore()
    # Completion order must not determine display order.
    for name in ("claude", "deepseek", "gemini", "codex", "unknown"):
        store.update(UsageSnapshot(name, daily=Quota(25, 100, "%")))
    store.update(UsageSnapshot("claude", ok=False, error="timed out"))
    client = TestClient(build_app(store, _fixed_config()))
    page_config = _page_config(client)
    assert page_config.pop("settings_token")
    assert page_config.pop("settings") == {
        "layout": {"mode": "custom", "rows": 2, "columns": 3}, "show_claude_gpt": True,
        "show_claude_model_limits": True,
        "provider_order": ["codex", "claude"],
        "enabled_providers": ["claude", "codex"],
        # Derived from the provider tables rather than spelled out: the claim
        # is that the page ships exactly one key flag per keyed provider and
        # one region per regional one, which shouldn't need rewriting here
        # every time a provider is added.
        **_account_settings(),
    }
    assert page_config == {
        "adaptive": False,
        "rows": 2,
        "columns": 3,
        "cells": [None, "codex", None, None, None, "claude"],
        "display_names": web_module.DISPLAY_NAME,
        "refresh_interval_s": 7.5,
        "show_remaining": True,
        "reset_countdown": True,
    }
    entries = client.get("/api/snapshots").json()
    assert [entry["provider"] for entry in entries] == ["codex", "claude"]
    assert entries[1]["stale"] == "timed out"
    assert entries[1]["daily"]["pct"] == 25


def test_web_adaptive_layout_ignores_positions_and_fixed_dimensions():
    config = _fixed_config()
    config.layout.adaptive = True
    config.layout.rows = config.layout.columns = 1
    store = SnapshotStore()
    for name in reversed(list(config.providers)):
        store.update(UsageSnapshot(name))
    client = TestClient(build_app(store, config))
    expected = ["claude", "codex", "gemini", "deepseek"]
    assert _page_config(client)["cells"] == expected
    assert [entry["provider"] for entry in client.get("/api/snapshots").json()] == expected


def test_web_autoplacement_and_omitted_providers():
    config = Config(providers={"codex": ProviderConfig(), "claude": ProviderConfig((2, 1))})
    client = TestClient(build_app(SnapshotStore(), config))
    assert _page_config(client)["cells"] == ["codex", "claude", None, None]


def _render_in_js(config, data, actions="", api_error=None):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the browser script")
    html = TestClient(build_app(SnapshotStore(), config)).get("/").text
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
    # Run the actual served JavaScript with a minimal DOM, without introducing
    # a browser dependency. Capture the initial placeholders before rendering
    # out-of-order snapshots, plus the configured grid and refresh timer.
    harness = """
const fs = require('node:fs');
const vm = require('node:vm');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const classes = new Set();
const elements = {};
function element(id) {
  if (!elements[id]) elements[id] = {
    style: {}, value: '', hidden: false, textContent: '', listeners: {}, attrs: {},
    classList: {toggle: (name, enabled) => enabled ? classes.add(name) : classes.delete(name)},
    addEventListener(name, fn) { this.listeners[name] = fn; },
    setAttribute(name, value) { this.attrs[name] = String(value); },
    getAttribute(name) { return this.attrs[name]; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    focus() {},
    showModal() { this.open = true; },
    close() { this.open = false; if (this.listeners.close) this.listeners.close(); },
  };
  return elements[id];
}
const cards = element('cards');
const writes = [];
let interval;
const context = vm.createContext({
  document: {getElementById: element},
  fetch: (url, options) => {
    if (!options) return new Promise(() => {});
    writes.push({url, ...options});
    // Mirror the endpoint's shape, not just the echoed body: the page reads
    // key/region state back out of the response after every save.
    return Promise.resolve({ok: !input.api_error, json: async () => input.api_error
      ? {error: input.api_error} : {...input.settings, ...JSON.parse(options.body)}});
  },
  setInterval: (fn, ms) => { interval = ms; },
  setTimeout: () => 1, clearTimeout: () => {},
  // Reordering happens on the grip inside a provider row. The minimal DOM
  // has no real nodes to drag, so tests press the grip's arrow keys, which
  // is the same entry point a keyboard user takes.
  moveGrip: (name, key) => elements['provider-switches'].listeners.keydown(
    {target: {closest: () => ({dataset: {grip: name}})}, key, preventDefault() {}}),
});
(async () => {
vm.runInContext(input.script, context);
const loading = cards.innerHTML;
context.renderCards(input.data);
await vm.runInContext('(async () => {' + input.actions + '})()', context);
process.stdout.write(JSON.stringify({loading, html: cards.innerHTML, style: cards.style,
  classes: [...classes], interval, writes, status: element('layout-status').textContent,
  error: element('layout-error').textContent, errorHidden: element('layout-error').hidden,
  order: vm.runInContext('activeOrder', context),
  providerSwitchHtml: Object.keys(elements).filter(id => id.startsWith('provider-toggle-'))
    .map(id => elements[id].innerHTML).join(''),
  optionsHidden: Object.fromEntries(Object.keys(elements).filter(id => id.endsWith('-options'))
    .map(id => [id.replace('-options', ''), elements[id].hidden])),
  discloseExpanded: Object.fromEntries(Object.keys(elements).filter(id => id.startsWith('disclose-'))
    .map(id => [id.replace('disclose-', ''), elements[id].attrs['aria-expanded']])),
  open: element('settings').open}));
})().catch(error => { console.error(error); process.exit(1); });
"""
    result = subprocess.run(
        [node, "-e", harness], input=json.dumps({
            "script": script, "data": data, "actions": actions,
            "api_error": api_error, "settings": _page_config(TestClient(build_app(SnapshotStore(), config)))["settings"],
        }),
        text=True, capture_output=True, check=True, timeout=10,
    )
    return json.loads(result.stdout)


def test_browser_preserves_fixed_cells_and_loading_positions():
    data = [snapshot_to_dict(UsageSnapshot(name)) for name in ("claude", "gemini", "codex")]
    rendered = _render_in_js(_fixed_config(), data)
    assert rendered["interval"] == 7500
    assert rendered["style"] == {
        "gridTemplateColumns": "repeat(3, minmax(0, 1fr))",
        "gridTemplateRows": "repeat(2, auto)",
    }
    for html in (rendered["loading"], rendered["html"]):
        assert html.count('class="empty-cell"') == 4
        assert html.index("Codex") < html.index("Claude")
        assert "Antigravity" not in html
    assert rendered["loading"].count("loading…") == 2
    partial = _render_in_js(_fixed_config(), data[:1])
    assert partial["html"].count("loading…") == 1
    assert partial["html"].index("Codex") < partial["html"].index("Claude")


def test_browser_adaptive_layout_and_empty_configuration():
    config = _fixed_config()
    config.layout.adaptive = True
    config.web.layout.mode = "adaptive"
    rendered = _render_in_js(config, [])
    assert rendered["classes"] == ["adaptive"]
    assert rendered["style"] == {"gridTemplateColumns": "", "gridTemplateRows": ""}
    assert rendered["html"].count('class="card"') == 4
    assert 'class="empty-cell"' not in rendered["html"]
    empty = _render_in_js(Config(providers={}), [])
    assert "no providers enabled" in empty["html"]


def test_grid_settings_save_reload_and_switch_to_adaptive():
    cfg = Config.defaults()
    saved = _render_in_js(cfg, [], """
      openSettings(); preset(2);
      await document.getElementById('layout-form').listeners.submit({preventDefault() {}});
    """)
    assert saved["open"] is True
    assert json.loads(saved["writes"][0]["body"]) == {
        "layout": {"mode": "custom", "rows": 2, "columns": 2}, "show_claude_gpt": True,
        "show_claude_model_limits": True,
        "provider_order": ["claude", "codex", "gemini", "deepseek"],
        "enabled_providers": ["claude", "codex", "gemini", "deepseek"],
    }
    assert saved["writes"][0]["headers"]["X-Aitop-Token"]
    assert saved["status"] == "Settings saved to config."
    cfg.web.layout = WebLayout("custom", 2, 2)
    restored = _render_in_js(cfg, [])
    assert restored["style"]["gridTemplateColumns"] == "repeat(2, minmax(0, 1fr))"
    assert restored["html"].count('class="card"') == 4
    reset = _render_in_js(cfg, [], """
      openSettings(); modeInput.value = 'adaptive';
      await document.getElementById('layout-form').listeners.submit({preventDefault() {}});
    """)
    assert json.loads(reset["writes"][0]["body"])["layout"]["mode"] == "adaptive"
    assert reset["style"]["gridTemplateColumns"] == ""


def test_closing_menu_flushes_pending_grid_changes():
    rendered = _render_in_js(_fixed_config(), [], """
      openSettings(); preset(1); await document.getElementById('close-settings').listeners.click();
    """)
    assert rendered["html"].count('class="empty-cell"') == 0
    assert rendered["style"]["gridTemplateColumns"] == "repeat(1, minmax(0, 1fr))"
    assert len(rendered["writes"]) == 1
    assert rendered["open"] is False


def test_grid_settings_reject_too_few_cells():
    rendered = _render_in_js(Config.defaults(), [], """
      openSettings(); modeInput.value = 'custom'; rowsInput.value = 1; columnsInput.value = 1;
      await document.getElementById('layout-form').listeners.submit({preventDefault() {}});
    """)
    assert rendered["errorHidden"] is False
    assert rendered["open"] is True
    assert rendered["html"].count('class="card"') == 4
    assert rendered["writes"] == []


def test_small_saved_layout_falls_back_when_more_providers_are_enabled():
    cfg = Config.defaults()
    cfg.web.layout = WebLayout("custom", 1, 1)
    rendered = _render_in_js(cfg, [])
    assert rendered["style"]["gridTemplateColumns"] == ""


def test_autosave_failure_keeps_dialog_and_unsaved_changes_open():
    rendered = _render_in_js(Config.defaults(), [], """
      openSettings(); preset(2); await flushMenuSave();
    """, api_error="Config is read-only")
    assert rendered["style"]["gridTemplateColumns"] == "repeat(2, minmax(0, 1fr))"
    assert rendered["open"] is True
    assert rendered["error"] == "Config is read-only"
    assert rendered["status"] == ""
    cancelled = _render_in_js(Config.defaults(), [], """
      openSettings(); preset(2); await flushMenuSave(); await closeSettings();
    """, api_error="Config is read-only")
    assert cancelled["style"]["gridTemplateColumns"] == "repeat(2, minmax(0, 1fr))"
    assert cancelled["open"] is True


def test_grid_adaptive_override_keeps_disabled_providers_hidden():
    cfg = _fixed_config()
    cfg.web.layout.mode = "adaptive"
    rendered = _render_in_js(cfg, [])
    assert rendered["classes"] == ["adaptive"]
    assert rendered["html"].count('class="card"') == 2
    assert 'class="empty-cell"' not in rendered["html"]


def test_menu_order_autosaves_and_flushes_on_close():
    cfg = Config.defaults()
    previewed = _render_in_js(cfg, [], "openSettings(); moveGrip('deepseek', 'ArrowUp');")
    assert previewed["order"] == ["claude", "codex", "deepseek", "gemini"]
    assert previewed["html"].index('DeepSeek') < previewed["html"].index('Antigravity')
    assert previewed["writes"] == []
    cancelled = _render_in_js(cfg, [], "openSettings(); moveGrip('deepseek', 'ArrowUp'); await closeSettings();")
    assert cancelled["html"].index('DeepSeek') < cancelled["html"].index('Antigravity')
    assert len(cancelled["writes"]) == 1
    saved = _render_in_js(cfg, [], "openSettings(); moveGrip('deepseek', 'ArrowUp'); await flushMenuSave();")
    assert json.loads(saved["writes"][0]["body"])["provider_order"] == ["claude", "codex", "deepseek", "gemini"]


def test_a_grip_at_the_end_of_the_order_cannot_move_further():
    # The step off either end has no target, so it is a no-op rather than a
    # wrap-around -- and it must not queue a save of an unchanged order.
    cfg = Config.defaults()
    top = _render_in_js(cfg, [], "openSettings(); moveGrip('claude', 'ArrowUp');")
    assert top["order"] == ["claude", "codex", "gemini", "deepseek"]
    assert top["writes"] == []
    bottom = _render_in_js(cfg, [], "openSettings(); moveGrip('deepseek', 'ArrowDown'); await flushMenuSave();")
    assert bottom["order"] == ["claude", "codex", "gemini", "deepseek"]
    assert bottom["writes"] == []


def test_a_disabled_provider_cannot_be_dragged_into_the_order():
    # Only enabled providers hold a place in the order, so a grip on an
    # off row must refuse both as a source and as a drop target.
    rendered = _render_in_js(Config.defaults(), [], """
      openSettings();
      moveGrip('kimi', 'ArrowUp');
      if (beginRowDrag('kimi')) throw new Error('a disabled row started a drag');
      moveRow('claude', 'kimi');
    """)
    assert rendered["order"] == ["claude", "codex", "gemini", "deepseek"]
    assert rendered["writes"] == []


def test_autosave_queues_latest_changes_while_a_request_is_running():
    rendered = _render_in_js(Config.defaults(), [], """
      openSettings();
      const originalFetch = fetch;
      let release, requests = 0;
      fetch = (...args) => requests++ === 0
        ? new Promise(resolve => { release = () => resolve(originalFetch(...args)); })
        : originalFetch(...args);
      groupInput.checked = false;
      groupInput.listeners.change();
      const firstSave = flushMenuSave();
      providerSwitches.listeners.change({target: {dataset: {provider: 'deepseek'}, checked: false}});
      preset(2);
      release();
      await firstSave;
      await closeSettings();
    """)
    writes = [json.loads(write["body"]) for write in rendered["writes"]]
    assert len(writes) == 2
    assert writes[0]["show_claude_gpt"] is False
    assert "deepseek" in writes[0]["enabled_providers"]
    assert "deepseek" not in writes[1]["enabled_providers"]
    assert writes[1]["layout"] == {"mode": "custom", "rows": 2, "columns": 2}
    assert rendered["open"] is False


def test_autosave_debounces_key_edits_and_flushes_on_close():
    rendered = _render_in_js(Config.defaults(), [], """
      openSettings();
      apiKeyInput.value = 'test-partial'; apiKeyInput.listeners.input();
      apiKeyInput.value = 'test-complete-key'; apiKeyInput.listeners.input();
      await closeSettings();
    """)
    assert len(rendered["writes"]) == 1
    assert json.loads(rendered["writes"][0]["body"])["deepseek_api_key"] == "test-complete-key"
    assert rendered["open"] is False


def _keyless(monkeypatch):
    """A config whose keyed providers really have no key, env included."""
    for name in API_KEY_PROVIDERS:
        for var in (name.upper() + "_API_KEY", "ZAI_API_KEY", "ZHIPU_API_KEY", "MOONSHOT_API_KEY"):
            monkeypatch.delenv(var, raising=False)
    return Config.defaults()


def test_menu_keeps_a_configured_providers_options_collapsed(monkeypatch):
    # The five keyed providers used to render their key and region rows
    # permanently, which is most of the menu's height. Once a key is stored
    # there is nothing to act on, so the section starts closed.
    cfg = _keyless(monkeypatch)
    cfg.providers["glm"].enabled = True
    cfg.providers["glm"].api_key = "test-glm-credential"
    cfg.providers["deepseek"].api_key = "test-deepseek-credential"
    rendered = _render_in_js(cfg, [], "openSettings();")
    assert rendered["optionsHidden"]["glm"] is True
    assert rendered["optionsHidden"]["deepseek"] is True
    assert 'data-disclose="glm"' in rendered["providerSwitchHtml"]
    assert 'aria-expanded="false"' in rendered["providerSwitchHtml"]
    # Providers with nothing to configure get no chevron at all.
    assert 'data-disclose="codex"' not in rendered["providerSwitchHtml"]


def test_menu_opens_expanded_where_an_enabled_provider_still_needs_a_key(monkeypatch):
    cfg = _keyless(monkeypatch)
    cfg.layout.adaptive = True  # so the extra provider actually gets a cell
    cfg.providers["glm"].enabled = True
    rendered = _render_in_js(cfg, [], "openSettings();")
    assert rendered["optionsHidden"]["glm"] is False
    assert rendered["optionsHidden"]["deepseek"] is False
    assert 'data-disclose="glm" aria-expanded="true"' in rendered["providerSwitchHtml"]
    # Gemini's options are a preference, not setup, so they stay out of the way.
    assert rendered["optionsHidden"]["gemini"] is True
    # So do a keyless provider's options while the provider itself is off.
    assert rendered["optionsHidden"]["kimi"] is True


def test_disclosure_chevron_opens_and_closes_a_provider_section(monkeypatch):
    cfg = _keyless(monkeypatch)
    cfg.providers["glm"].enabled = True
    cfg.providers["glm"].api_key = "test-glm-credential"
    opened = _render_in_js(cfg, [], """
      openSettings(); providerSwitches.listeners.click({target: {dataset: {disclose: 'glm'}}});
    """)
    assert opened["optionsHidden"]["glm"] is False
    assert opened["discloseExpanded"]["glm"] == "true"
    closed = _render_in_js(cfg, [], """
      openSettings();
      providerSwitches.listeners.click({target: {dataset: {disclose: 'glm'}}});
      providerSwitches.listeners.click({target: {dataset: {disclose: 'glm'}}});
    """)
    assert closed["optionsHidden"]["glm"] is True
    assert closed["discloseExpanded"]["glm"] == "false"
    # Opening a section is a view preference, not a setting worth a request.
    assert opened["writes"] == [] and closed["writes"] == []


def test_turning_on_a_provider_that_needs_a_key_reveals_its_fields(monkeypatch):
    cfg = _keyless(monkeypatch)
    rendered = _render_in_js(cfg, [], """
      openSettings();
      providerSwitches.listeners.change({target: {dataset: {provider: 'kimi'}, checked: true}});
    """)
    assert rendered["optionsHidden"]["kimi"] is False


def test_a_collapsed_providers_key_still_saves(monkeypatch):
    cfg = _keyless(monkeypatch)
    cfg.providers["deepseek"].api_key = "test-deepseek-credential"
    rendered = _render_in_js(cfg, [], """
      openSettings();
      apiKeyInput.value = 'test-replacement-key'; apiKeyInput.listeners.input();
      await closeSettings();
    """)
    assert rendered["optionsHidden"]["deepseek"] is True
    assert json.loads(rendered["writes"][0]["body"])["deepseek_api_key"] == "test-replacement-key"


def test_invalid_layout_does_not_queue_a_save_or_close_the_menu():
    rendered = _render_in_js(Config.defaults(), [], """
      openSettings(); preset(2);
      columnsInput.value = ''; columnsInput.listeners.input();
      await closeSettings();
    """)
    assert rendered["writes"] == []
    assert rendered["errorHidden"] is False
    assert rendered["open"] is True


def test_card_reorder_saves_immediately_and_rolls_back_on_failure():
    cfg = Config.defaults()
    saved = _render_in_js(cfg, [], "await reorderCards('claude', 'deepseek');")
    assert json.loads(saved["writes"][0]["body"])["provider_order"] == ["codex", "gemini", "deepseek", "claude"]
    assert saved["html"].index('DeepSeek') < saved["html"].index('Claude Code')
    assert saved["status"] == "Card order saved to config."
    failed = _render_in_js(cfg, [], "await reorderCards('claude', 'deepseek');", api_error="read-only file")
    assert failed["html"].index('Claude Code') < failed["html"].index('DeepSeek')
    assert 'read-only file' in failed["status"]


def test_native_drag_survives_browser_cancelling_the_pointer_stream():
    _render_in_js(Config.defaults(), [], """
      dragState = {source: 'claude', target: 'codex'};
      cards.listeners.pointercancel({pointerId: 1});
      if (!dragState) throw new Error('Native drag was cancelled');
      dragState = null;
    """)


def test_saved_order_is_used_by_cards_and_menu_in_custom_grid():
    cfg = Config.defaults()
    cfg.web.layout = WebLayout("custom", 2, 3)
    cfg.provider_order = ["deepseek", "gemini", "codex", "claude"]
    rendered = _render_in_js(cfg, [], "openSettings();")
    assert rendered["order"] == ["deepseek", "gemini", "codex", "claude"]
    html = rendered["html"]
    assert html.index('DeepSeek') < html.index('Antigravity') < html.index('Codex') < html.index('Claude Code')
    assert html.count('class="empty-cell"') == 2


def test_group_toggle_autosaves_and_survives_menu_close():
    data = [snapshot_to_dict(UsageSnapshot("gemini", groups=[
        QuotaGroup("Gemini", daily=Quota(10, 100, "%")),
        QuotaGroup("Claude & GPT-OSS", daily=Quota(20, 100, "%")),
    ])), snapshot_to_dict(UsageSnapshot("claude"))]
    cfg = Config.defaults()
    cfg.show_claude_gpt = False
    rendered = _render_in_js(cfg, data)
    assert "GPT-OSS" not in rendered["html"]
    assert 'class="group-label"' not in rendered["html"]
    assert "Claude Code" in rendered["html"]
    assert "90.0% left" in rendered["html"]
    previewed = _render_in_js(cfg, data, "openSettings(); groupInput.checked = true; previewLayout();")
    assert "GPT-OSS" in previewed["html"]
    assert 'class="group-label">Gemini</div>' in previewed["html"]
    cancelled = _render_in_js(cfg, data, "openSettings(); groupInput.checked = true; groupInput.listeners.change(); await closeSettings();")
    assert "GPT-OSS" in cancelled["html"]
    assert json.loads(cancelled["writes"][0]["body"])["show_claude_gpt"] is True


@pytest.mark.parametrize("provider", ["claude", "codex", "gemini", "deepseek", "copilot", "glm", "openrouter", "kimi", "minimax", "grok", "xai"])
def test_provider_logos_are_served_locally_and_in_loading_cards(provider):
    client = TestClient(build_app(SnapshotStore()))
    response = client.get(f"/logos/{provider}.svg")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/svg+xml"
    config = Config.defaults()
    config.layout.adaptive = True
    config.providers[provider].enabled = True
    rendered = _render_in_js(config, [snapshot_to_dict(UsageSnapshot(provider))])
    for html in (rendered["loading"], rendered["html"]):
        assert f'src="/logos/{provider}.svg"' in html
    assert client.get("/logos/unknown.svg").status_code == 404


def test_webserver_starts_serves_and_stops():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()

    store = SnapshotStore()
    store.update(UsageSnapshot("claude", daily=Quota(25, 100, "%")))
    server = WebServer(store, host="127.0.0.1", port=port)
    server.start()
    try:
        resp = None
        for _ in range(100):
            try:
                resp = httpx.get(f"http://127.0.0.1:{port}/api/snapshots", timeout=1.0)
                if resp.status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.05)
        assert resp is not None and resp.status_code == 200
        assert resp.json()[0]["provider"] == "claude"
    finally:
        server.stop()


def test_is_wsl_detects_wsl2_kernel(monkeypatch):
    monkeypatch.setattr(platform, "release", lambda: "6.6.87.2-microsoft-standard-WSL2")
    assert is_wsl() is True


def test_is_wsl_false_on_plain_linux(monkeypatch):
    monkeypatch.setattr(platform, "release", lambda: "6.6.87.2-generic")
    assert is_wsl() is False


def test_resolve_host_widens_loopback_only_on_wsl(monkeypatch):
    monkeypatch.setattr(web_module, "is_wsl", lambda: True)
    assert resolve_host("127.0.0.1") == "0.0.0.0"
    assert resolve_host("0.0.0.0") == "0.0.0.0"
    assert resolve_host("192.168.1.5") == "192.168.1.5"


def test_resolve_host_keeps_loopback_when_not_wsl(monkeypatch):
    monkeypatch.setattr(web_module, "is_wsl", lambda: False)
    assert resolve_host("127.0.0.1") == "127.0.0.1"
    assert resolve_host("0.0.0.0") == "0.0.0.0"


def test_snapshot_to_dict_non_percent_value_and_has_data():
    d = snapshot_to_dict(UsageSnapshot("codex", weekly=Quota(30, 200, "messages")))
    assert d["has_data"] is True
    assert d["weekly"]["value"] == "30/200 messages (15.0%)"
    assert d["weekly"]["bar_pct"] == 15.0
    assert snapshot_to_dict(UsageSnapshot("codex"))["has_data"] is False


def test_index_js_is_a_thin_template_over_server_computed_fields():
    # The threshold/format/has-data logic lives in render.py and is sent
    # pre-computed; the browser JS must consume those fields, not carry a
    # second copy (which would drift when thresholds change).
    assert "q.bar_pct" in INDEX_HTML
    assert "q.value" in INDEX_HTML
    assert "s.has_data" in INDEX_HTML
    assert "s.daily_label" in INDEX_HTML
    assert "quotaValue" not in INDEX_HTML
    assert "hasData" not in INDEX_HTML
    assert "Math.min" not in INDEX_HTML
    assert "Math.round" not in INDEX_HTML


def test_snapshot_to_dict_claude_daily_label():
    assert snapshot_to_dict(UsageSnapshot("claude"))["daily_label"] == "session"
    assert snapshot_to_dict(UsageSnapshot("codex"))["daily_label"] == "session"
    assert snapshot_to_dict(UsageSnapshot("gemini"))["daily_label"] == "daily"


@pytest.mark.parametrize('name', ['glm'])
def test_region_change_back_is_queued_during_save(name):
    cfg = Config.defaults()
    cfg.layout.adaptive = True
    cfg.providers[name].enabled = True
    rendered = _render_in_js(cfg, [], """
      openSettings();
      const input = document.getElementById('""" + name + """-region');
      const originalFetch = fetch;
      let release, requests = 0;
      fetch = (...args) => requests++ === 0
        ? new Promise(resolve => { release = () => resolve(originalFetch(...args)); })
        : originalFetch(...args);
      input.value = 'china'; input.listeners.change();
      const firstSave = flushMenuSave();
      input.value = 'global'; input.listeners.change();
      release();
      await firstSave;
      await closeSettings();
    """)
    writes = [json.loads(write['body']) for write in rendered['writes']]
    assert [write[name + '_region'] for write in writes] == ['china', 'global']
    assert rendered['open'] is False


@pytest.mark.parametrize("previous", [UsageSnapshot("glm", ok=False, error="Missing key"), UsageSnapshot("glm")])
def test_store_replaces_old_error_or_empty_snapshot_with_current_error(previous):
    store = SnapshotStore()
    store.update(previous)
    store.update(UsageSnapshot("glm", ok=False, error="No Coding Plan"))
    entry = store.entries()[0]
    assert entry["error"] == "No Coding Plan"
    assert entry["stale"] is None


def test_claude_per_model_limit_renders_as_one_row_without_a_divided_section():
    snap = UsageSnapshot(
        "claude",
        daily=Quota(5, 100, "%"),
        weekly=Quota(33, 100, "%"),
        groups=[QuotaGroup("Fable", weekly=Quota(64, 100, "%"))],
    )
    d = snapshot_to_dict(snap)
    assert d["flat_groups"] is True
    html = _render_in_js(Config.defaults(), [d], "")["html"]
    assert "weekly (Fable)" in html
    assert "36.0% left" in html  # the web view shows remaining by default
    # No titled section for it.
    assert 'class="group"' not in html
    assert "group-label" not in html
    # ...and it comes straight after the all-models weekly row.
    assert html.index("67.0% left") < html.index("weekly (Fable)") < html.index("36.0% left")


def test_copilot_pools_render_as_one_row_each_on_the_web():
    snap = UsageSnapshot("copilot", groups=[QuotaGroup("Premium requests", monthly=Quota(25, 100, "%")),
                                            QuotaGroup("Chat", monthly=Quota(0, 0, "%", unlimited=True))])
    d = snapshot_to_dict(snap)
    assert d["flat_groups"] is True
    config = Config.defaults()
    config.layout.adaptive = True
    config.providers["copilot"].enabled = True  # opt-in, so off by default
    html = _render_in_js(config, [d], "")["html"]
    assert ">Premium requests<" in html and ">Chat<" in html and "75.0% left" in html
    assert "monthly" not in html
    assert 'class="group"' not in html and "group-label" not in html


def test_a_shared_reset_note_is_shown_once_on_the_web():
    note = "Resets 2027-01-01T00:00:00+00:00"
    snap = UsageSnapshot("copilot", groups=[QuotaGroup("Chat", monthly=Quota(0, 100, "%", note)),
                                            QuotaGroup("Completions", monthly=Quota(0, 100, "%", note))])
    config = Config.defaults()
    config.layout.adaptive = True
    config.providers["copilot"].enabled = True
    html = _render_in_js(config, [snapshot_to_dict(snap)], "")["html"]
    card = re.search(r'<section class="card" data-provider="copilot".*?</section>', html, re.S).group(0)
    assert card.count('class="note"') == 1
    assert card.index(">Completions<") < card.index('class="note"')


def test_gemini_groups_still_render_as_titled_sections_on_the_web():
    snap = UsageSnapshot("gemini", groups=[QuotaGroup("Gemini", weekly=Quota(6, 100, "%")),
                                           QuotaGroup("Claude & GPT-OSS", weekly=Quota(35, 100, "%"))])
    d = snapshot_to_dict(snap)
    assert d["flat_groups"] is False
    html = _render_in_js(Config.defaults(), [d], "")["html"]
    assert 'class="group"' in html and "group-label" in html
    assert "weekly (Gemini)" not in html


def _claude_fable_dict():
    from aitop.models import QuotaGroup
    return snapshot_to_dict(UsageSnapshot(
        "claude", daily=Quota(5, 100, "%"), weekly=Quota(33, 100, "%"),
        groups=[QuotaGroup("Fable", weekly=Quota(64, 100, "%"))],
    ))


def test_web_claude_card_shows_per_model_limits_by_default():
    config = Config.defaults()
    config.layout.adaptive = True
    rendered = _render_in_js(config, [_claude_fable_dict()], "")
    assert "weekly (Fable)" in rendered["html"]


def test_web_claude_card_hides_per_model_limits_when_switched_off():
    config = Config.defaults()
    config.layout.adaptive = True
    config.show_claude_model_limits = False
    rendered = _render_in_js(config, [_claude_fable_dict()], "")
    assert "weekly (Fable)" not in rendered["html"]
    assert "33.0%" in rendered["html"] or "67.0%" in rendered["html"]
