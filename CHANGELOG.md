# Changelog

## Unreleased

- Add an xAI Platform card for the xAI API. It shows the team's prepaid credit and what the team has been charged today, this week, and this month, read from xAI's Management API with a team management key (from **console.x.ai → Settings → Management Keys**). Set the key under **Menu → Providers → xAI Platform** or in `XAI_MANAGEMENT_KEY`. The card is opt-in, and it is separate from the Grok card, which reads the Grok Build subscription.
- Show Antigravity's card as **Antigravity** rather than **Antigravity (agy)**.
- Make the GitHub Copilot card compact. Each pool is now one row named after it (`Premium requests`, `Chat`, `Completions`) rather than a heading over a `monthly` row with a blank line between pools, in both the web view and the terminal UI. A reset date every pool shares is shown once, under the last row.
- Remove the dashed line at the top of the Antigravity card in the web view.

## v1.7 — 2026-12-01

- Add an option to hide Claude's per-model weekly limits. Turn off **Per-model weekly limits (Fable)** under **Menu → Providers → Claude Code**, or set `show_claude_model_limits = false`, and the Claude card shows only its session and all-models weekly rows. It applies in both the web view and the terminal UI and defaults to on.

- Show Claude's per-model weekly limits. Claude Code's `/usage` screen now has a `Current week (Fable)` bar under the all-models one; the Claude card shows it as one more row, `weekly (Fable)`, under the existing session and weekly bars. Any other per-model weekly limit Claude adds appears the same way. Claude Code leaves the per-model bar off its screen on most closely spaced polls, so aitop keeps showing the last value it read for up to 30 minutes rather than letting the group blink. The value is kept in aitop's cache directory, so it survives a restart and is shared between a background service and a TUI running at the same time.

- Poll Claude every 3 minutes instead of every round. Polled every 30 seconds, Claude Code's usage lookup gets rate-limited and its `/usage` screen then omits the per-model bars for five minutes at a time, in aitop and in your own Claude Code sessions alike. The new per-provider `refresh_interval_s` setting controls this (`[providers.claude] refresh_interval_s = 0` restores the old behaviour) and works for any provider. Pressing `r` still refreshes everything at once, and a failed fetch is retried on the next round.

- Fix the Windows logon task in the [WSL service guide](docs/wsl.md). WSL stops a distribution about 30 seconds after its last `wsl.exe` client exits, even with systemd and lingering, so the documented launcher (`--exec /bin/true`) started aitop only for WSL to stop it again. The launcher now runs `--exec /bin/sleep infinity` to keep a client attached. If you set up the task before, change `start-wsl.vbs` the same way.

Upgrade the package and restart aitop.

## v1.6.1 — 2026-10-22

- Fix the Grok card with Grok Build 1.0.67, which asks whether to trust the working directory before the dashboard opens. aitop now accepts that prompt for its own private workspace (never your repository), as it already does for Claude and Gemini, instead of ending the poll on it.

Upgrade the package and restart aitop.

## v1.6 — 2026-10-10

- Add Grok Build monitoring. The card shows the subscription's weekly limit (or monthly, on plans that have one) and its reset countdown, read from the `/usage` screen of `grok dashboard`, which keeps polls out of Grok's session history. Grok is opt-in.
- Reset countdowns also understand the `Resets: October 15, 01:00` form.

Upgrade the package, restart aitop, and enable Grok under **Menu → Providers**.

## v1.5.4 — 2026-10-08

- Fix an empty Codex card with codex-cli 0.161.0. That release connects to a shared background server by default, and on some accounts it exits at startup asking to be rerun with `--no-daemon`. aitop now passes `--no-daemon` when the installed Codex CLI supports it, and leaves it off for older versions that don't.
- Show Codex startup failures as errors. When Codex exits before it shows its screen, the card now displays Codex's own error message instead of looking healthy but empty.

Upgrade the package and restart aitop.

## v1.5.3 — 2026-10-05

- Show Codex's 5-hour limit on plans that have one. The rolling `5h limit:` row from `codex /status` now appears as a **session** row above the weekly limit, in both the terminal and the browser. Plans without a 5h window are unchanged.

Upgrade the package and restart aitop.

## v1.5.2 — 2026-10-05

- Fix an empty Codex card on plans without a weekly limit. `codex /status` shows a different limit row depending on the subscription: Plus and Pro show a weekly limit, while Free and Go show only a monthly pool. aitop now reads both and shows each one as its own row, so a monthly pool is never labelled weekly. On those plans each Codex poll also finishes early again instead of running to the full timeout.

Upgrade the package and restart aitop.

## v1.5.1 — 2026-09-23

- Fix an empty dashboard for config files generated by pre-release builds. Those files numbered grid cells from 0 (`[0, 0]` top-left), so under today's 1-based coordinates every card fell outside the grid and was hidden. aitop now recognises such a file and shifts its positions by one; `[-1, -1]` still turns a provider off, and a file that declares itself 1-based is read as before.

Upgrade the package and restart aitop.

## v1.5 — 2026-09-16

- Honour `show_claude_gpt` and `provider_order` in the terminal UI, not only the web view. The dashboard now hides Antigravity's Claude & GPT-OSS pool when that preference is off, and lays its cards out in the saved provider order — so dragging a card in the browser moves it in the terminal too.
- Move both keys out of `[web]` to the top level, alongside `show_remaining` and `reset_countdown`, since they are no longer web-only. Existing files keep working: the `[web]` copies are still read, and the next save through the Menu rewrites them at the top level.
- Notify a running dashboard when the only change is the card order. The change detector compared sets of provider names, so a reorder never reached the terminal UI.

Upgrade the package and restart aitop.

## v1.4 — 2026-09-09

- Add **OpenAI Platform** and **Claude Platform** cards, showing what an organization has been charged today, this week, and this month from each vendor's cost API. Both are opt-in and need an *organization admin* key — an ordinary inference key is refused — so `OPENAI_ADMIN_KEY` and `ANTHROPIC_ADMIN_KEY` are read before the plain `*_API_KEY` names. Neither platform publishes a readable balance, so these cards show spend alone.
- Reorder providers in the **Providers** tab by dragging a row by its grip, with arrow keys on a focused grip for the keyboard. The separate **Provider order** list is gone from **Layouts**; the order it saved is unchanged.

Upgrade the package, restart aitop, and reload the browser. Enable OpenAI Platform or Claude Platform under **Menu → Providers** and enter an organization admin key.

## v1.3 — 2026-09-07

- Show the saved API key as a masked preview in each provider's field, replacing the "Key configured. Leave blank to keep." note. Only the last four characters reach the browser; the key itself never leaves the process, and leaving the field blank still keeps it.
- Collapse each provider's key and region controls behind a chevron on its Menu row. A provider that is enabled but still has no key opens by itself, as does one you turn on, so setup stays in front of you.
- Trim the Menu's explanatory lines and put region and key on one row, stacking them again on narrow screens. The Providers tab no longer scrolls on a laptop.

Upgrade the package, restart aitop, and reload the browser.

## v1.2.1 — 2026-09-07

- Read MiniMax's `base_resp` status codes, confirmed against a live account: report an absent Token Plan subscription and a wrong-region key distinctly instead of inferring both from missing counters.
- Search MiniMax's `model_remains` payload through lists as well as objects, since a subscribed account may report per-model entries.
- Toggle providers from the switch only. The Menu rows were labels, so clicking a provider's name silently turned it on or off; the name is now tied to its switch with `aria-labelledby` instead.

Upgrade the package, restart aitop, and reload the browser.

## v1.2 — 2026-09-06

- Add Kimi pay-as-you-go balance monitoring for Moonshot Global and China accounts, marking a balance at or below zero as insufficient because the vendor then rejects every call.
- Add MiniMax Token Plan monitoring with rolling 5-hour session and weekly request quotas. The endpoint is not vendor-documented; a key without a Token Plan reports that rather than failing.
- Add region selectors for Kimi and MiniMax alongside GLM's, and accept `MOONSHOT_API_KEY` for Kimi. Both providers are opt-in.
- Document starting WSL at Windows sign-in, so the service runs without opening a terminal.

Upgrade the package, restart aitop, and reload the browser. Enable Kimi or MiniMax under **Menu → Providers**, pick the region matching the account, and enter its API key.

## v1.1 — 2026-09-06

- Add GLM Coding Plan quota monitoring for Z.ai and BigModel accounts.
- Report GLM account errors clearly and replace outdated dashboard errors when no valid usage was fetched.
- Add compact, automatically saved API key and region controls, disabled when their provider is off. GLM is opt-in.
- Add OpenRouter credit and spend monitoring from an API key. A key with a spending limit reports what is left on it; an uncapped key falls back to the account's credits, and drops the balance rather than failing if that endpoint is refused.
- Show uncapped spend windows (today, this week, this month) as plain amounts in both interfaces, since they have no vendor-set cap to draw a bar from. OpenRouter is opt-in.

Upgrade the package, restart aitop, and reload the browser. Enable GLM or OpenRouter under **Menu → Providers** and enter an API key for each you want polled.

## v1.0.1 — 2026-09-06

- Add GitHub Copilot account quotas using an existing GitHub CLI login or environment token, with monthly pools, unlimited allowances, and reset countdowns in both interfaces.
- Add a Copilot provider switch, logo, mock data, and setup documentation. Copilot is off by default to preserve existing layouts.
- Split the Menu into Providers and Layouts tabs, keeping layout and ordering together.
- Nest compact Claude & GPT-OSS and API key controls under Antigravity and DeepSeek; disable each sub-option when its provider is off.
- Save Menu changes automatically, queue edits made during a save, and finish pending saves before closing. Show errors with a Retry button when saving fails.

Upgrade the package, restart aitop, and reload the browser. Enable Copilot under **Menu → Providers** after authenticating GitHub on the machine running aitop.

## v1.0 — 2026-09-06

First stable release. Python package version: **1.0.0**.

- Monitor Claude Code, Codex, Antigravity, and DeepSeek in the terminal or browser.
- Show remaining quota with matching labels and severity colours in both interfaces.
- Display session reset timers in hours and minutes, and longer windows in days, hours, and minutes.
- Keep the last good values when a provider fails, with a stale indicator.
- Configure adaptive or fixed terminal grids and responsive web layouts.
- Save web layouts, provider order, and Antigravity group visibility to `config.toml`.
- Turn providers on/off in the Menu, updating polling and the TUI immediately.
- Configure a DeepSeek API key through a masked Menu field; saved keys use owner-only file permissions and are never returned by the settings API.
- Hide the redundant Gemini title when Antigravity's Claude group is hidden.
- Reorder web cards by dragging, touch, arrow keys, or the Menu.
- Run the web dashboard without a terminal using `--headless`, with a systemd service example for WSL2 startup.
- Include provider logos, updated branding, demo screenshots, and configuration and service guides.

### Install

Requires Python 3.11 or later. Install the attached wheel with:

```bash
python -m pip install aitop-1.0.0-py3-none-any.whl
aitop --mock
```

Live mode requires authenticated provider CLIs on `PATH`, or `DEEPSEEK_API_KEY` for DeepSeek. See the README for setup.

### Existing installations

Existing config files remain supported. Remaining quota and reset countdowns are enabled by default; set `show_remaining = false` or `reset_countdown = false` for the previous display. Existing `[web]` display overrides take precedence for the browser.

Restart aitop after upgrading. Web service users should restart `aitop.service` and reload the browser.
