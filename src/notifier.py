"""Telegram alert sender. Failures never crash the caller — the watcher
must always continue scanning other symbols even if Telegram is down.
"""
from __future__ import annotations

import os
import sys
import time

import requests

_TELEGRAM_SEND_URL = "https://api.telegram.org/bot{token}/sendMessage"
_TELEGRAM_TIMEOUT_SEC = 10
# One retry for TRANSIENT failures only (connection reset / timeout, 429,
# 5xx). The run-log archive shows a lost alert on a single
# "Connection reset by peer"; alerts are the owner's main window into the
# bots, so a duplicate on a lost response beats a silent drop. A bad
# token or chat id (other 4xx) is not retried.
_TELEGRAM_ATTEMPTS = 2
_TELEGRAM_RETRY_WAIT_SEC = 2.0


def send_alert(message: str) -> bool:
    """POST `message` to Telegram as plain text. Returns True on success,
    False on any failure. Errors are written to stderr — they do NOT raise.
    """
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print(
            "[notifier] TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set — skipping send",
            file=sys.stderr,
        )
        return False
    for attempt in range(1, _TELEGRAM_ATTEMPTS + 1):
        last = attempt == _TELEGRAM_ATTEMPTS
        try:
            resp = requests.post(
                _TELEGRAM_SEND_URL.format(token=token),
                data={"chat_id": chat_id, "text": message},
                timeout=_TELEGRAM_TIMEOUT_SEC,
            )
        except requests.RequestException as exc:  # reset, timeout, DNS...
            print(f"[notifier] Telegram send failed (attempt {attempt}/"
                  f"{_TELEGRAM_ATTEMPTS}): {exc}", file=sys.stderr)
            if last:
                return False
            time.sleep(_TELEGRAM_RETRY_WAIT_SEC)
            continue
        except Exception as exc:
            print(f"[notifier] Telegram send failed: {exc}", file=sys.stderr)
            return False
        if resp.ok:
            return True
        print(
            f"[notifier] Telegram returned {resp.status_code} (attempt "
            f"{attempt}/{_TELEGRAM_ATTEMPTS}): {resp.text[:200]}",
            file=sys.stderr,
        )
        transient = resp.status_code == 429 or resp.status_code >= 500
        if last or not transient:
            return False
        time.sleep(_TELEGRAM_RETRY_WAIT_SEC)
    return False


def format_setup_alert(result: dict, regime: str, auto_execute: bool = False) -> str:
    """Build the Telegram message for a qualifying setup result.

    When `auto_execute` is True, the footer line tells the user the
    watcher will attempt execution on its own (a follow-up "ENTRY
    PLACED" or "ENTRY BLOCKED" alert will land shortly).
    """
    setup_name = "Pullback" if result["setup"] == "A" else "Breakout Retest"
    header = f"🔔 SETUP QUALIFIED — {result['symbol']} (Setup {result['setup']} — {setup_name})"

    passed_count = sum(1 for c in result["conditions"] if c["passed"])
    total = len(result["conditions"])
    checklist_lines = [f"Regime: {regime} ✓", f"{passed_count}/{total} conditions passed:"]
    for c in result["conditions"]:
        tick = "✓" if c["passed"] else "✗"
        checklist_lines.append(f"{tick} {c['name']}: {c['detail']}")

    entry = result.get("entry")
    stop = result.get("stop")
    atr = result.get("atr")
    levels_lines: list[str] = []
    if entry is not None and stop is not None:
        risk_pct = (entry - stop) / entry * 100
        tp1 = entry + 1.5 * (entry - stop)
        tp2 = entry + 3.0 * (entry - stop)
        levels_lines = [
            "",
            "Suggested levels:",
            f"Entry: ~{entry:.4f}",
            f"Stop:  ~{stop:.4f} ({-risk_pct:.2f}%)",
            f"TP1:   ~{tp1:.4f} (+1.5R)",
            f"TP2:   ~{tp2:.4f} (+3R)",
        ]
        if atr is not None:
            stop_dist_atr = (entry - stop) / atr
            levels_lines.append(f"Stop dist: {stop_dist_atr:.2f}x 4H ATR(14)")

    if auto_execute:
        footer = ["", "→ Auto-execute is ON. Bundle order incoming."]
    else:
        footer = ["", "→ Open Claude Code → ask the Alpaca MCP to confirm and execute."]

    return "\n".join([header, ""] + checklist_lines + levels_lines + footer)


def format_entry_placed(symbol: str, setup: str, exec_result: dict) -> str:
    """Telegram message confirming an auto-execution bundle was placed."""
    filled_qty = exec_result.get("entry_filled_qty")
    filled_avg = exec_result.get("entry_filled_avg_price")
    notional = (filled_qty * filled_avg) if (filled_qty and filled_avg) else None
    complete = exec_result.get("protective_orders_complete")
    icon = "📥" if complete else "⚠️"
    suffix = "" if complete else " — PROTECTIVE ORDERS INCOMPLETE"

    lines = [
        f"{icon} ENTRY PLACED — {symbol} (Setup {setup}){suffix}",
        "",
        f"Filled qty:  {filled_qty}",
        f"Avg price:   {filled_avg}",
        f"Notional:    ${notional:.2f}" if notional is not None else "Notional:    n/a",
        "",
        f"Stop:        {exec_result.get('stop_price')} "
        f"(order_id: {exec_result.get('stop_order_id') or 'FAILED'})",
        f"TP1 (+1.5R): {exec_result.get('tp1_price')} "
        f"(order_id: {exec_result.get('tp1_order_id') or 'FAILED'})",
        f"TP2 (+3R):   {exec_result.get('tp2_price')} "
        f"(order_id: {exec_result.get('tp2_order_id') or 'FAILED'})",
    ]
    if exec_result.get("errors"):
        lines.append("")
        lines.append("Errors:")
        for e in exec_result["errors"]:
            lines.append(f"  - {e}")
        if not complete:
            lines.append("")
            lines.append("⚠️ INTERVENE: position is open but protective coverage is partial.")
    return "\n".join(lines)


def format_entry_blocked(symbol: str, setup: str, reason: str) -> str:
    """Telegram message when a qualified setup was blocked at a safety
    gate. Currently NOT sent as its own alert (per Phase 5a scoping —
    silent skip). Included here so the scan summary can render it.
    """
    return f"🚫 ENTRY BLOCKED — {symbol} (Setup {setup}): {reason}"


def format_protected_entry(result: dict) -> str:
    """Telegram message for a Phase 3 protected entry (one verified
    stop; TP1/TP2 are application-managed levels, not resting orders)."""
    qty = result.get("filled_qty")
    avg = result.get("avg_fill_price")
    notional = (qty * avg) if (qty and avg) else None
    lines = [
        f"📥 ENTRY PROTECTED — {result.get('symbol')} "
        f"(trade {result.get('trade_id')})",
        "",
        f"Filled qty:  {qty}",
        f"Avg price:   {avg}",
        f"Notional:    ${notional:.2f}" if notional is not None else "Notional:    n/a",
        "",
        f"Stop order:  {result.get('stop_order_id')} (verified, full qty)",
        f"TP1 level:   {result.get('tp1')} (app-managed)",
        f"TP2 level:   {result.get('tp2')} (app-managed)",
    ]
    return "\n".join(lines)


def format_management_action(action: dict) -> str:
    """Telegram message for one in-trade management action (Phase 5b)."""
    sym = action.get("symbol", "?")
    kind = action.get("action")

    if kind == "regime_close":
        body = [
            f"🚨 REGIME EXIT — {sym}",
            "",
            f"Daily regime flipped {action.get('regime')}.",
            f"Closed at market (qty {action.get('qty')}).",
            f"Close order: {action.get('close_order_id') or 'FAILED'}",
        ]
        if action.get("cancelled_orders"):
            body.append(f"Cancelled {len(action['cancelled_orders'])} open order(s) first.")
        if action.get("error"):
            body.append(f"⚠️ {action['error']}")
        return "\n".join(body)

    if kind == "time_stop":
        body = [
            f"⏰ TIME STOP — {sym}",
            "",
            f"Position aged {action.get('age_days'):.1f} days without TP1.",
            f"Closed at market (qty {action.get('qty')}).",
            f"Close order: {action.get('close_order_id') or 'FAILED'}",
        ]
        if action.get("cancelled_orders"):
            body.append(f"Cancelled {len(action['cancelled_orders'])} open order(s) first.")
        if action.get("error"):
            body.append(f"⚠️ {action['error']}")
        return "\n".join(body)

    if kind == "breakeven_move":
        if action.get("success"):
            return "\n".join([
                f"🔄 STOP → BREAKEVEN — {sym}",
                "",
                f"TP1 detected as filled. Remaining qty {action.get('qty')}.",
                f"Stop moved from {action.get('old_stop_price')} "
                f"to {action.get('stop_price')} (entry avg).",
                f"New stop order: {action.get('new_stop_order_id')}",
            ])
        return "\n".join([
            f"⚠️ STOP-MOVE FAILED — {sym}",
            "",
            "TP1 filled but couldn't move stop to breakeven.",
            f"Error: {action.get('error')}",
            "",
            "INTERVENE: position protection may be compromised.",
        ])

    if kind == "trail_raise":
        if action.get("success"):
            return "\n".join([
                f"📈 TRAIL RAISED — {sym} (runner)",
                "",
                f"HWM since TP2: {action.get('hwm')}",
                f"ATR(14): {action.get('atr14')}",
                f"Stop moved from {action.get('old_stop_price')} "
                f"to {action.get('stop_price')} (HWM - 2×ATR).",
                f"New stop order: {action.get('new_stop_order_id')}",
            ])
        return "\n".join([
            f"⚠️ TRAIL-RAISE FAILED — {sym} (runner)",
            "",
            f"Error: {action.get('error')}",
            "INTERVENE: runner protection may be compromised.",
        ])

    if kind == "runner_exit":
        return "\n".join([
            f"🏁 RUNNER EXIT — {sym}",
            "",
            f"Trigger: {action.get('trigger')}",
            f"4H close {action.get('h4_close')} < EMA20 {action.get('h4_ema20')}",
            f"Closed at market (qty {action.get('qty')}).",
            f"Close order: {action.get('close_order_id') or 'FAILED'}",
        ])

    if kind == "error":
        return f"⚠️ MANAGEMENT ERROR — {sym}\n\n{action.get('error')}"

    return f"Management action ({kind}) — {sym}: {action}"


def format_lifecycle_lines(stats: dict) -> list[str]:
    """Return a list of summary lines for the scan summary. Empty list
    if there's nothing meaningful to show (no trades yet, or auto-execute
    disabled).
    """
    if not stats or not stats.get("enabled"):
        return []
    if "error" in stats:
        return ["", f"Lifecycle: fetch error ({stats['error']})"]
    if stats["total_closed"] == 0 and stats["open_trades"] == 0:
        return []

    lines = ["", f"Lifecycle (last {stats['days_back']}d):"]
    if stats["open_trades"]:
        lines.append(f"  Open: {stats['open_trades']}")
    if stats["total_closed"] > 0:
        wr = stats["win_rate"] or 0.0
        lines.append(
            f"  Closed: {stats['total_closed']} "
            f"({stats['wins']}W / {stats['losses']}L · {wr*100:.0f}% win-rate)"
        )
        lines.append(f"  Realized P&L: ${stats['total_pl_usd']:+.2f}")
        if stats.get("mean_r") is not None:
            lines.append(
                f"  Mean R: {stats['mean_r']:+.2f}R "
                f"(best {stats['best_r']:+.2f}R, worst {stats['worst_r']:+.2f}R)"
            )
        if stats.get("expectancy_warning"):
            lines.append(f"  ⚠️ {stats['expectancy_warning']}")
    return lines


def format_scan_summary(
    scan_results: list[dict],
    errors: list[str],
    run_started,
    next_scan_eat: str,
    run_kind: str = "primary",
    mgmt_actions: list[dict] | None = None,
    lifecycle: dict | None = None,
) -> str:
    """End-of-run pulse message sent on every scan.

    Header switches on outcome so the user can see at a glance whether to
    act: 🟢 green light (a setup qualified), 🔴 stand down (clean scan, no
    entries), ⚠️ errors (something failed mid-scan). A `(FALLBACK)` tag is
    appended when `run_kind == "fallback"` — i.e. the primary cron missed
    and the safety-net cron picked it up later.
    """
    # A setup slot may be None (Setup A retired from live scanning).
    any_qualified = any(
        (r["setup_a"] or {}).get("qualified")
        or (r["setup_b"] or {}).get("qualified")
        for r in scan_results
    )
    if errors:
        header = "⚠️ DAILY SCAN — ERRORS"
    elif any_qualified:
        header = "🟢 DAILY SCAN — GREEN LIGHT"
    else:
        header = "🔴 DAILY SCAN — STAND DOWN"
    if run_kind == "fallback":
        header += " (FALLBACK)"

    ts = run_started.strftime("%Y-%m-%d %H:%M UTC")
    lines = [header, ts, ""]

    for r in scan_results:
        sym = r["symbol"]
        regime = r["regime"]
        qualifying = [s for s in (r["setup_a"], r["setup_b"])
                      if s and s["qualified"]]
        if qualifying:
            tags = ", ".join(f"Setup {q['setup']} qualified" for q in qualifying)
            lines.append(f"• {sym} — {regime} · {tags}")
        else:
            lines.append(f"• {sym} — {regime} · no entry")
        # Per-symbol execution outcome (auto-execute mode only)
        for note in r.get("execution_notes", []):
            lines.append(f"   ↳ {note}")

    if mgmt_actions:
        lines.append("")
        lines.append(f"Management actions this scan: {len(mgmt_actions)}")
        for a in mgmt_actions:
            kind = a.get("action", "?")
            sym = a.get("symbol", "?")
            lines.append(f"  - {kind} on {sym}")

    lifecycle_lines = format_lifecycle_lines(lifecycle or {})
    lines.extend(lifecycle_lines)

    if errors:
        lines.append("")
        lines.append("Errors:")
        for e in errors:
            lines.append(f"  - {e}")

    lines.append("")
    lines.append(f"Next scan: {next_scan_eat}")
    if any_qualified:
        lines.append("→ See detailed alert(s) above.")
    elif not errors:
        lines.append("Long-only spec → no action while bearish.")

    return "\n".join(lines).rstrip()
