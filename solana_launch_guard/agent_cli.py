from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import time
from dataclasses import replace
from pathlib import Path

from openai import OpenAIError

from .agent_capital import CapitalBook
from .agents import (
    AgentCoordinator,
    AgentModel,
    AgentRecord,
    AgentRole,
    Arbitration,
    RiskArbiter,
    RiskPolicy,
    RiskSnapshot,
    TradeAction,
)
from .config import _dotenv_value
from .entry_context import recent_volatility
from .hunter_shadow_strategy import (
    ShadowRecoveryPolicy,
    assess_entry,
    assess_exit,
    hunter_reentry_cooldown_minutes,
    last_exit_epoch,
    paper_min_token_age_minutes,
    reentry_block_reason,
    reentry_cooldown_reason,
    too_young_reason,
)
from .jupiter_quotes import jupiter_prices
from .live_trial_ledger import principal_sale_fraction
from .live_trial_runner import (
    HUNTER_EQUITY_USD,
    HUNTER_MOMENTUM_MAX_OPEN_POSITIONS,
    HUNTER_NORMAL_MAX_OPEN_POSITIONS,
    _live_arbiter,
    live_entry_gate,
)
from .openai_agents import OpenAIProposalModel, connection_test
from .strategy_profile import StrategyProfile


def load_dotenv(path: str = ".env") -> None:
    file_path = Path(path)
    if not file_path.exists():
        return
    for raw_line in file_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip():
            os.environ.setdefault(key.strip(), _dotenv_value(value))


def friendly_api_error(exc: Exception) -> str:
    code = str(getattr(exc, "code", "") or "")
    message = str(exc).casefold()
    if code in {"credit_balance_exhausted", "insufficient_quota"} or any(
        phrase in message
        for phrase in ("no credits remaining", "credit balance", "insufficient_quota")
    ):
        return (
            "OpenAI API credits are exhausted. Add API credits at "
            "https://platform.openai.com/settings/organization/billing/ "
            "and then rerun this command. No trade was executed."
        )
    if "invalid_api_key" in code or "incorrect api key" in message:
        return "OPENAI_API_KEY was rejected. Replace it in .env and try again."
    return f"OpenAI API request failed: {exc}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run Launch Guard AI-agent connection and paper-only tests."
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--test-api",
        action="store_true",
        help="make one synthetic HOLD request; never access a wallet or execute",
    )
    group.add_argument(
        "--paper-demo",
        action="store_true",
        help="ask all three agents about synthetic data and arbitrate in paper mode",
    )
    group.add_argument(
        "--initialize-capital",
        type=float,
        metavar="USD_PER_AGENT",
        help="create three isolated shadow accounts without wallet access",
    )
    group.add_argument(
        "--capital-status",
        action="store_true",
        help="show shadow cash, reserved capital, and open-position counts",
    )
    group.add_argument("--shadow-performance", action="store_true", help="show persisted hunter shadow-trade performance")
    group.add_argument(
        "--live-trial-status", action="store_true",
        help="inspect the separate, persistent live-trial budget without initiating trades",
    )
    group.add_argument(
        "--funnel-report", action="store_true",
        help="count currently tracked candidates by recommendation decision and, "
             "for each, by the live hunter entry policy's state and blocking reasons",
    )
    group.add_argument(
        "--live-trial-stop", action="store_true",
        help="write a durable operator stop and halt the current live trial",
    )
    group.add_argument(
        "--live-trial-report", action="store_true",
        help="show a persisted report of confirmed live-trial fills",
    )
    group.add_argument(
        "--shadow-once",
        action="store_true",
        help="make one decision per agent from current read-only snapshots",
    )
    group.add_argument(
        "--shadow-portfolio-sell-once",
        action="store_true",
        help="review one priced sell recommendation with the portfolio agent only",
    )
    group.add_argument(
        "--shadow-core-once",
        action="store_true",
        help="review Solana opportunities and priced sell guidance, plus copy "
             "trader when a leader signal is fresh",
    )
    group.add_argument(
        "--shadow-core-loop",
        action="store_true",
        help="run Hunter and Portfolio Manager every 60 seconds until Ctrl+C, "
             "plus Copy Trader whenever a leader signal is fresh",
    )
    group.add_argument(
        "--live-test-preflight",
        action="store_true",
        help="simulate the one-time $5 mainnet canary; never broadcast",
    )
    group.add_argument(
        "--live-test-execute",
        action="store_true",
        help="rerun simulation and broadcast the one-time $5 mainnet canary",
    )
    parser.add_argument(
        "--confirm",
        help="required literal confirmation for --live-test-execute",
    )
    return parser


def paper_demo(model: OpenAIProposalModel) -> dict[str, object]:
    coordinator = AgentCoordinator(model)
    scenarios = (
        (
            AgentRecord("hunter-v1", AgentRole.OPPORTUNITY_HUNTER),
            {
                "mode": "paper",
                "market": {
                    "mint": "SYNTHETIC_MINT",
                    "liquidity_usd": 25_000,
                    "price_change_m5_pct": 3,
                    "buys_m5": 30,
                    "sells_m5": 20,
                },
            },
        ),
        (
            AgentRecord("portfolio-v1", AgentRole.PORTFOLIO_MANAGER),
            {
                "mode": "paper",
                "owned_position": {
                    "mint": "SYNTHETIC_MINT",
                    "value_usd": 5,
                    "unrealized_pnl_pct": 8,
                },
            },
        ),
        (
            AgentRecord("copy-v1", AgentRole.COPY_TRADER),
            {
                "mode": "paper",
                "observed_leader_trade": {
                    "leader_wallet": "SYNTHETIC_PUBLIC_WALLET",
                    "mint": "SYNTHETIC_MINT",
                    "price_move_since_entry_pct": 1,
                },
            },
        ),
    )
    risk = RiskSnapshot(
        mode="paper",
        equity_usd=500,
        liquidity_usd=25_000,
        quoted_price_impact_pct=1,
    )
    results: list[dict[str, object]] = []
    for record, context in scenarios:
        proposal, arbitration = coordinator.ask(record, context, risk)
        results.append(
            {
                "agent_id": record.agent_id,
                "role": record.role.value,
                "proposal": {
                    "action": proposal.action.value,
                    "mint": proposal.mint,
                    "requested_usd": proposal.requested_usd,
                    "confidence": proposal.confidence,
                    "thesis": proposal.thesis,
                    "evidence": list(proposal.evidence),
                    "leader_wallet": proposal.leader_wallet,
                },
                "arbitration": {
                    "approved": arbitration.approved,
                    "approved_usd": arbitration.approved_usd,
                    "reasons": list(arbitration.reasons),
                },
            }
        )
    return {"mode": "paper", "live_execution": False, "agents": results}


def _read_json(path: str) -> dict[str, object]:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"could not read shadow input {path}: {exc}") from exc
    return value if isinstance(value, dict) else {}


def _first_dict(value: object) -> dict[str, object]:
    if isinstance(value, list):
        return next((item for item in value if isinstance(item, dict)), {})
    return {}


def _priced_sell_signal(value: object) -> dict[str, object]:
    if not isinstance(value, list):
        return {}
    priorities = {"EXIT WARNING": 3, "PROTECT PROFIT": 2, "TAKE PARTIAL": 1}
    eligible = []
    for item in value:
        if not isinstance(item, dict) or item.get("chain") != "solana":
            continue
        if item.get("decision") not in priorities:
            continue
        try:
            price = float(item.get("current_price") or 0)
            amount = float(item.get("current_value_usd") or 0)
            liquidity = float(item.get("liquidity_usd") or 0)
        except (TypeError, ValueError):
            continue
        if all(map(math.isfinite, (price, amount, liquidity))) and price > 0 and amount >= 2 and liquidity > 0:
            eligible.append(item)

    def _sort_key(x: dict[str, object]) -> tuple[int, float]:
        return priorities[str(x["decision"])], float(str(x["current_value_usd"]))

    return max(eligible, key=_sort_key, default={})


def _solana_opportunity(value: object) -> dict[str, object]:
    if not isinstance(value, list):
        return {}
    for item in value:
        if (
            isinstance(item, dict)
            and item.get("chain") == "solana"
            and item.get("decision") not in {"AVOID", None}
            and isinstance(item.get("mint"), str)
            and 32 <= len(item["mint"]) <= 44
        ):
            return item
    return {}


def _snapshot_is_fresh(snapshot: dict[str, object], *, now: float | None = None) -> bool:
    try:
        age = (time.time() if now is None else now) - float(str(snapshot.get("generated_at") or 0))
    except (TypeError, ValueError):
        return False
    return 0 <= age <= 15


def funnel_report() -> dict[str, object]:
    """Count currently tracked candidates by recommendation decision, and by
    the live hunter entry policy's own state and blocking reasons.

    The recommendation engine's decision (WAIT FOR PULLBACK, PULLBACK
    STARTED, BUY ZONE, ...) already shows up in the recommendation
    dashboard and phone alerts. It is not what gates a live hunter buy -
    decide_hunter_entry re-checks every fresh candidate against a second,
    stricter policy (assess_entry), and a candidate can fail that silently
    with no visible trace anywhere else. This aggregates both layers so a
    strategy question ("why isn't the trial buying anything?") can be
    answered from real counts instead of guessing which single gate is
    actually starving entries.
    """
    recommendations = _read_json(
        os.getenv("RECOMMENDATION_SNAPSHOT_PATH", "launch_guard_recommendations.json")
    )
    tracked_raw = recommendations.get("tracked_candidates", [])
    candidates: list[dict[str, object]] = [
        item for item in (tracked_raw if isinstance(tracked_raw, list) else [])
        if isinstance(item, dict)
    ]
    policy = ShadowRecoveryPolicy.from_env()
    decision_counts: dict[str, int] = {}
    entry_state_counts: dict[str, int] = {}
    blocking_reason_counts: dict[str, int] = {}
    for candidate in candidates:
        decision = str(candidate.get("decision") or "UNKNOWN")
        decision_counts[decision] = decision_counts.get(decision, 0) + 1
        review = assess_entry(candidate, policy)
        state = str(review["state"])
        entry_state_counts[state] = entry_state_counts.get(state, 0) + 1
        if state != "BUY_READY":
            for code in review["failure_codes"]:
                blocking_reason_counts[code] = blocking_reason_counts.get(code, 0) + 1
    return {
        "generated_at": recommendations.get("generated_at"),
        "total_candidates": len(candidates),
        "recommendation_decision_counts": decision_counts,
        "hunter_entry_state_counts": entry_state_counts,
        "hunter_entry_blocking_reasons": dict(
            sorted(
                blocking_reason_counts.items(), key=lambda item: item[1], reverse=True
            )
        ),
    }


def _copy_fresh_prices() -> bool:
    return os.getenv("COPY_RULE_FRESH_PRICE", "1").strip().lower() not in {"0", "false", "no"}


def _env_float_cli(name: str, default: float) -> float:
    raw = os.getenv(name)
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


class HunterRulesModel:
    """The shadow loop's decisions, with no model and no API call.

    hunter-v1: assess_entry (surfaced to every hunter context as
    recovery_reviews) already produces a deterministic BUY_READY verdict per
    candidate - the same rule wide_cycle uses (best BUY_READY candidate by
    signal_score). copy-v1: follow a leader's fresh buy unless the copy is
    late (see _copy_proposal). portfolio-v1: always HOLD; the paper books exit
    their own positions by rule. Earlier versions delegated copy-v1 and
    portfolio-v1 to an OpenAI model, which was never needed to be profitable,
    cost ~20 s per failed call once the credits ran out, and left copy-v1 with
    zero trades."""

    HUNTER_ORDER_USD = 5.0

    def _copy_proposal(self, context: dict[str, object]) -> dict[str, object]:
        """copy-v1 without a model: follow a leader's fresh buy unless the copy
        is already late. A copy is late when the signal is older than
        COPY_RULE_MAX_AGE_SECONDS (default 300), the price already ran more than
        COPY_RULE_MAX_RISE_PCT (default 10) above the leader's fill (chasing), or
        sits more than COPY_RULE_MAX_DROP_PCT (default 15) below it (the leader's
        trade is underwater). Re-entry, volatility and quote-freshness checks are
        applied by the caller."""
        hold = {"action": "HOLD", "mint": "", "confidence": 1.0}
        signal = context.get("observed_leader_trade")
        if not isinstance(signal, dict) or not signal.get("mint"):
            return {**hold, "thesis": "no leader signal"}
        try:
            age = time.time() - float(signal.get("detected_at") or 0)
            move = float(signal.get("price_move_since_entry_pct") or 0)
        except (TypeError, ValueError):
            return {**hold, "thesis": "leader signal malformed"}
        max_age = _env_float_cli("COPY_RULE_MAX_AGE_SECONDS", 300.0)
        max_rise = _env_float_cli("COPY_RULE_MAX_RISE_PCT", 10.0)
        max_drop = _env_float_cli("COPY_RULE_MAX_DROP_PCT", 15.0)
        who = signal.get("leader") or "leader"
        if age > max_age:
            return {**hold, "thesis": f"{who}'s buy is {age:.0f}s old (limit {max_age:g}s)"}
        if move > max_rise:
            return {**hold, "thesis": f"price already {move:+.1f}% above {who}'s fill (limit +{max_rise:g}%)"}
        if move < -max_drop:
            return {**hold, "thesis": f"price {move:+.1f}% below {who}'s fill (limit -{max_drop:g}%)"}
        wallet = signal.get("leader_wallet")
        if not wallet:
            return {**hold, "thesis": f"{who}'s signal has no attributed wallet"}
        return {"action": "BUY", "mint": signal["mint"], "leader_wallet": wallet,
                "requested_usd": self.HUNTER_ORDER_USD, "confidence": 0.9,
                "thesis": f"rules-based copy of {who}: {age:.0f}s old, {move:+.1f}% since their fill"}

    def propose(
        self, *, role: AgentRole, context: dict[str, object]
    ) -> dict[str, object]:
        if role is AgentRole.PORTFOLIO_MANAGER:
            return {"action": "HOLD", "mint": "", "confidence": 1.0,
                    "thesis": "rules-based: portfolio-v1 makes no model call; the "
                              "paper books exit their own positions by rule"}
        if role is AgentRole.COPY_TRADER:
            return self._copy_proposal(context)
        reviews = context.get("recovery_reviews")
        reviews = reviews if isinstance(reviews, dict) else {}
        watched = context.get("watched_candidates")
        watched = watched if isinstance(watched, list) else []
        ready = [
            c for c in watched
            if isinstance(c, dict)
            and reviews.get(c.get("mint"), {}).get("state") == "BUY_READY"
        ]
        if not ready:
            return {"action": "HOLD", "mint": "", "confidence": 1.0,
                    "thesis": "no watched candidate is BUY_READY"}
        pick = max(ready, key=lambda c: float(c.get("signal_score") or 0))
        return {
            "action": "BUY", "mint": pick["mint"],
            "requested_usd": self.HUNTER_ORDER_USD, "confidence": 0.9,
            "thesis": f"rules-based entry: BUY_READY, score {pick.get('signal_score')}",
        }


def shadow_core_loop(book: CapitalBook, *, interval_seconds: int = 10) -> None:
    # 60 s while each cycle could call an OpenAI model; the loop now makes no
    # API call, and a leader's buy can run 80-200% inside a minute, so it checks
    # every 10 s (5 s at the fastest).
    if interval_seconds < 5:
        raise ValueError("shadow loop interval must be at least 5 seconds")
    last_seen: tuple[object, object, object] | None = None
    # Built once so its model-down cooldown survives between cycles.
    model: HunterRulesModel | None = None
    try:
        while True:
            try:
                recommendations = _read_json(os.getenv("RECOMMENDATION_SNAPSHOT_PATH", "launch_guard_recommendations.json"))
                portfolio = _read_json(os.getenv("PORTFOLIO_SNAPSHOT_PATH", "launch_guard_portfolio.json"))
                copy_data = _read_json(os.getenv(
                    "AGENT_COPY_SIGNAL_PATH", "launch_guard_copy_signals.json"
                ))
                fresh = (
                    _snapshot_is_fresh(recommendations) and bool(_solana_opportunity(recommendations.get("candidates")) or (recommendations.get("tracked_candidates") and any((book.load() or {}).get("agents", {}).get(agent, {}).get("positions") for agent in ("hunter-v1", "copy-v1")))),
                    _snapshot_is_fresh(portfolio) and bool(
                        _priced_sell_signal(portfolio.get("signals"))
                        or portfolio.get("loss_sale_reviews")
                    ),
                    _snapshot_is_fresh(copy_data) and bool(copy_data.get("signals")),
                )
                signature = (
                    recommendations.get("generated_at") if fresh[0] else None,
                    portfolio.get("generated_at") if fresh[1] else None,
                    copy_data.get("generated_at") if fresh[2] else None,
                )
                if any(fresh) and signature != last_seen:
                    if model is None:
                        model = HunterRulesModel()
                    result = shadow_once(model, book, core_only=True)
                    print(json.dumps(result, indent=2), flush=True)
                    last_seen = signature
                elif not any(fresh):
                    print(
                        "No fresh eligible Hunter, Portfolio or Copy input; waiting.",
                        flush=True,
                    )
            except (OpenAIError, ValueError, RuntimeError, OSError) as exc:
                message = friendly_api_error(exc) if isinstance(exc, OpenAIError) else str(exc)
                print(f"Shadow cycle skipped: {message}", flush=True)
            time.sleep(interval_seconds)
    except KeyboardInterrupt:
        print("Shadow agents stopped.", flush=True)


def shadow_once(model: AgentModel | None, book: CapitalBook, *, portfolio_sell_only: bool = False, core_only: bool = False) -> dict[str, object]:
    recommendations = _read_json(
        os.getenv("RECOMMENDATION_SNAPSHOT_PATH", "launch_guard_recommendations.json")
    )
    portfolio = _read_json(
        os.getenv("PORTFOLIO_SNAPSHOT_PATH", "launch_guard_portfolio.json")
    )
    copy_data = _read_json(
        os.getenv("AGENT_COPY_SIGNAL_PATH", "launch_guard_copy_signals.json")
    )
    recovery_policy = ShadowRecoveryPolicy.from_env()
    shadow_arbiter = RiskArbiter(RiskPolicy(max_order_usd=5, max_position_pct=100, max_open_positions=2))
    observed_raw = recommendations.get("candidates", [])
    tracked_raw = recommendations.get("tracked_candidates", [])
    observed: list[object] = observed_raw if isinstance(observed_raw, list) else []
    tracked: list[object] = tracked_raw if isinstance(tracked_raw, list) else []
    fresh_quotes = {
        item["mint"]: item for item in (tracked + observed)
        if isinstance(item, dict) and item.get("chain") == "solana"
        and isinstance(item.get("mint"), str)
        and 0 <= time.time() - float(item.get("quoted_at") or 0) <= 15
    } if _snapshot_is_fresh(recommendations) else {}
    # Same gates as the live trial (MOMENTUM BUY pause, strategy profile),
    # so the shadow hunter only buys what live hunter-v1 would - unless
    # HUNTER_SHADOW_IGNORE_FREEZE is set, which drops only this paper loop's
    # own gate so it can explore what the freeze blocks, same as wide-v1.
    # live_trial.py and decide_hunter_entry (the real entry path) never read
    # this flag and are unaffected either way.
    entry_profile = StrategyProfile.from_env()
    ignore_freeze = os.getenv("HUNTER_SHADOW_IGNORE_FREEZE", "false").lower() == "true"

    min_age_minutes = paper_min_token_age_minutes()

    def _hunter_entry_review(candidate: dict) -> dict:
        review = assess_entry(candidate, recovery_policy)
        review = review if ignore_freeze else live_entry_gate(
            candidate, review, profile=entry_profile)
        too_young = too_young_reason(candidate, time.time(), min_age_minutes)
        if too_young is None:
            return review
        # Applies even with the freeze ignored: that bypasses the live gate,
        # not the paper-only guard against minutes-old tokens that rug.
        return {**review, "state": "PAUSED",
                "reasons": [too_young, *review.get("reasons", [])]}

    candidate_reviews = {
        item["mint"]: _hunter_entry_review(fresh_quotes[item["mint"]])
        for item in observed
        if isinstance(item, dict) and item.get("mint") in fresh_quotes
    }
    shadow_reviews: list[dict[str, object]] = []
    from .swing_manager import load_evidence, managed_exit_review
    swing_enabled = os.getenv("SWING_SHADOW_MANAGER_ENABLED", "false").lower() == "true"
    trend_evidence = load_evidence() if swing_enabled else {}

    if not portfolio_sell_only:
        # Existing position marks and exits use the same fresh, read-only quote
        # snapshot as entries; a missing quote can never silently sell a token.
        # hunter-v1 and copy-v1 positions are marked and exited by the same
        # rules (a copy-v1 buy used to have no exit logic at all).
        # copy-v1 exits fast on a fixed target and stop (a leader's buy can pump
        # 100%+ in under a minute), priced from Jupiter every cycle; hunter-v1
        # keeps the shared recovery rules.
        copy_policy = replace(
            recovery_policy,
            early_take_pct=_env_float_cli("COPY_RULE_TAKE_PCT", 15.0),
            stop_loss_pct=_env_float_cli("COPY_RULE_STOP_PCT", 10.0),
            max_hold_seconds=_env_float_cli("COPY_RULE_MAX_HOLD_SECONDS", 600.0),
            stagnation_window_seconds=1800.0, lock_after_gain_pct=0.0,
            trailing_stop_pct=1000.0, young_token_minutes=0.0)
        copy_held = list((book.load() or {}).get("agents", {}).get("copy-v1", {})
                         .get("positions", {}))
        # A held token that has left the board has no fresh board quote, so its
        # exits never ran (hunter-v1's HOOKED sat open for 14 hours): price those
        # from Jupiter too. copy-v1 uses Jupiter for every position.
        hunter_off_board = [
            m for m in (book.load() or {}).get("agents", {}).get("hunter-v1", {})
            .get("positions", {}) if m not in fresh_quotes]
        copy_jup = (jupiter_prices(copy_held + hunter_off_board)
                    if (copy_held or hunter_off_board) and _copy_fresh_prices() else {})
        for exit_agent in ("hunter-v1", "copy-v1"):
            exit_policy = copy_policy if exit_agent == "copy-v1" else recovery_policy
            open_positions = (book.load() or {}).get("agents", {}).get(exit_agent, {}).get("positions", {})
            for mint, old_position in list(open_positions.items()):
                quote = fresh_quotes.get(mint)
                if mint in copy_jup and (exit_agent == "copy-v1" or quote is None):
                    quote = {**(quote or {}), "price": copy_jup[mint],
                             "price_currency": "USD", "quoted_at": time.time(),
                             "liquidity_usd": float((quote or {}).get("liquidity_usd")
                                                    or old_position.get("entry_liquidity_usd") or 0)}
                if quote is None:
                    shadow_reviews.append({"mint": mint, "state": "HOLD", "reasons": ["fresh matching quote unavailable"]})
                    continue
                if old_position.get("price_currency") != quote.get("price_currency"):
                    shadow_reviews.append({"mint": mint, "state": "HOLD", "reasons": ["quote currency differs from entry"]})
                    continue
                price = float(quote.get("price") or 0)
                if not math.isfinite(price) or price <= 0:
                    continue
                marked = book.mark_shadow_position(exit_agent, mint, price)
                review = (managed_exit_review(
                    marked, quote, exit_policy, trend_evidence.get(mint, {}),
                    now=time.time()) if swing_enabled else
                    assess_exit(marked, quote, exit_policy))
                if review.get("swing_handoff") and not book.delegate_shadow_exit(
                        exit_agent, mint, review):
                    review = assess_exit(marked, quote, exit_policy)
                    review["reasons"].append("swing allocation exhausted; ordinary exits apply")
                review.update({"agent_id": exit_agent, "mint": mint, "entry_price": marked["entry_price"], "current_price": price})
                state = review["state"]
                if state in {"EXIT", "EMERGENCY_EXIT", "TAKE_PARTIAL"}:
                    fraction = 1.0
                    stage = state
                    if state == "TAKE_PARTIAL":
                        if not marked.get("principal_recovered"):
                            fraction = principal_sale_fraction(
                                float(marked["allocated_usd"]),
                                float(marked["current_value_usd"]),
                            )
                            stage = "PRINCIPAL_RECOVERY"
                        else:
                            fraction = exit_policy.second_stage_fraction
                            stage = "SECOND_STAGE"
                    sell_value = float(marked["current_value_usd"]) * fraction
                    approval = shadow_arbiter.evaluate_shadow_exit(
                        sell_value,
                        RiskSnapshot(mode="shadow", liquidity_usd=float(quote.get("liquidity_usd") or 0),
                                     quote_age_seconds=max(0, time.time() - float(quote["quoted_at"])),
                                     quoted_price_impact_pct=float(quote.get("quoted_price_impact_pct") or 0)),
                    )
                    review["arbitration"] = {"approved": approval.approved, "approved_usd": approval.approved_usd,
                                             "reasons": list(approval.reasons)}
                    # The minimum sell keeps partial exits from becoming dust
                    # trades. It must not apply to closing the whole position: a
                    # rugged token worth $0.09 could never be sold, so its loss
                    # stayed unbooked and its slot and cash stayed reserved.
                    closes_everything = fraction >= 1.0
                    if approval.approved and (
                        approval.approved_usd >= exit_policy.min_sell_usd
                        or closes_everything
                    ):
                        fraction = min(1.0, approval.approved_usd / float(marked["current_value_usd"]))
                        if state in {"EXIT", "EMERGENCY_EXIT"} and fraction < 1:
                            stage = "EXIT_CHUNK"
                        slippage = float(quote.get("estimated_slippage_pct") or 0)
                        if not math.isfinite(slippage) or not 0 <= slippage < 100:
                            slippage = 0
                        review["shadow_fill"] = book.close_shadow_position(exit_agent, mint, fraction=fraction, stage=stage, slippage_pct=slippage)
                        review["remaining_position"] = (book.load() or {}).get("agents", {}).get(exit_agent, {}).get("positions", {}).get(mint)
                    else:
                        review["reasons"].append(f"shadow exit blocked or below ${exit_policy.min_sell_usd:.2f} minimum")
                shadow_reviews.append(review)
    candidate = _solana_opportunity(recommendations.get("candidates")) if core_only and _snapshot_is_fresh(recommendations) else ({} if core_only else _first_dict(recommendations.get("candidates")))
    holding = _priced_sell_signal(portfolio.get("signals")) if (portfolio_sell_only or core_only) and _snapshot_is_fresh(portfolio) else ({} if portfolio_sell_only or core_only else _first_dict(portfolio.get("signals")))
    leader = (
        _first_dict(copy_data.get("signals")) if _snapshot_is_fresh(copy_data) else {}
    )
    copy_fill_price: dict[str, float] = {}
    if leader and leader.get("mint") and _copy_fresh_prices():
        # The board's quote is up to ~30 s old and the leader's pump can run 100%
        # in that time: re-measure the move and set the fill from Jupiter.
        jup = jupiter_prices([str(leader["mint"])]).get(str(leader["mint"]))
        try:
            quote_price = float(str(leader.get("price") or 0))
            quote_move = float(str(leader.get("price_move_since_entry_pct") or 0))
            leader_fill = quote_price / (1 + quote_move / 100) if quote_price > 0 else 0.0
        except (TypeError, ValueError, ZeroDivisionError):
            leader_fill = 0.0
        if jup and leader_fill > 0:
            copy_fill_price[str(leader["mint"])] = jup
            leader = {**leader, "price": jup,
                      "price_move_since_entry_pct": (jup / leader_fill - 1) * 100,
                      "price_source": "jupiter"}
    # A leader's token the scorer rejected never reaches the board, so it has no
    # board quote and copy-v1's buy was blocked every time (6 proposals, 0 fills,
    # 2026-10-05). The signal carries its own quote (quoted, liquidity, pair),
    # refreshed with the snapshot: use it as copy-v1's entry quote. The arbiter's
    # liquidity floor still applies to it.
    if (leader and isinstance(leader.get("mint"), str) and leader["mint"]
            and leader["mint"] not in fresh_quotes
            and 0 <= time.time() - float(leader.get("quoted_at") or 0) <= 15
            and float(leader.get("price") or 0) > 0):
        fresh_quotes[leader["mint"]] = {
            "mint": leader["mint"], "chain": "solana", "symbol": leader.get("symbol"),
            "price": float(leader["price"]),
            "price_currency": str(leader.get("price_currency") or "USD"),
            "liquidity_usd": float(leader.get("liquidity_usd") or 0),
            "pair_address": leader.get("pair_address"),
            "pair_created_at_ms": leader.get("pair_created_at_ms"),
            "quoted_at": float(leader["quoted_at"]),
        }
    loss_sale_reviews_raw = portfolio.get("loss_sale_reviews")
    reviews = (
        [item for item in loss_sale_reviews_raw if isinstance(item, dict)]
        if _snapshot_is_fresh(portfolio) and isinstance(loss_sale_reviews_raw, list)
        else []
    )
    inputs: tuple[tuple[str, AgentRole, dict[str, object]], ...] = (
        ("hunter-v1", AgentRole.OPPORTUNITY_HUNTER, {
            "candidate": candidate,
            "watched_candidates": [item for item in observed
                                   if isinstance(item, dict) and item.get("chain") == "solana"
                                   and 0 <= time.time() - float(item.get("quoted_at") or 0) <= 15][:20]
                                  if _snapshot_is_fresh(recommendations) else [],
            "loss_sale_reviews": reviews,
        }),
        ("portfolio-v1", AgentRole.PORTFOLIO_MANAGER,
         {"owned_position": holding,
          "all_holdings": portfolio.get("signals", []),
          "loss_sale_reviews": reviews}),
        ("copy-v1", AgentRole.COPY_TRADER, {"observed_leader_trade": leader}),
    )
    if portfolio_sell_only and not holding:
        return {"mode": "shadow", "live_execution": False, "agents": [], "reason": "no priced Solana sell recommendation is available", "capital": book.public_status()}
    if portfolio_sell_only:
        inputs = (inputs[1],)
    if core_only:
        # Review portfolio exits first: each model request consumes time, and
        # a sell quote may age out while Hunter evaluates a separate token.
        # Copy-v1 only joins when it actually has a fresh leader signal -
        # unlike hunter/portfolio, "core" never means skipping it outright,
        # just that an empty-context agent costs nothing to leave out.
        inputs = tuple(
            item for item in (inputs[1], inputs[0], inputs[2]) if any(item[2].values())
        )
        if not inputs:
            return {"mode": "shadow", "live_execution": False, "agents": [], "hunter_candidate_reviews": candidate_reviews, "hunter_position_reviews": shadow_reviews, "reason": "no eligible Solana opportunity, priced sell recommendation, or leader copy signal", "capital": book.public_status()}
    if model is None:
        raise ValueError("an agent model is required for available shadow inputs")
    live_policy = _live_arbiter(
        min_liquidity_usd=recovery_policy.min_liquidity_usd,
        max_open_positions=(
            HUNTER_MOMENTUM_MAX_OPEN_POSITIONS + HUNTER_NORMAL_MAX_OPEN_POSITIONS
        ),
    ).policy
    # Paper only: HUNTER_SHADOW_IGNORE_DAILY_LOSS drops live's daily loss cap
    # for this loop so hunter keeps trading (and producing evidence) after a
    # bad day. live_trial's own arbiter never reads this flag.
    ignore_daily_loss = os.getenv(
        "HUNTER_SHADOW_IGNORE_DAILY_LOSS", "false").lower() == "true"
    hunter_shadow_arbiter = RiskArbiter(replace(
        live_policy,
        allowed_modes=("shadow",),
        max_daily_loss_pct=(
            float("inf") if ignore_daily_loss else live_policy.max_daily_loss_pct
        ),
    ))
    coordinator = AgentCoordinator(
        model,
        RiskArbiter(
            RiskPolicy(
                max_order_usd=5,
                max_position_pct=100,
                max_open_positions=2,
            )
        ),
    )
    results: list[dict[str, object]] = []
    for agent_id, role, context in inputs:
        account = {row.agent_id: row for row in book.accounts()}[agent_id]
        source = next((value for value in context.values() if isinstance(value, dict) and value), {})
        liquidity = float(str(source.get("liquidity_usd") or 0)) if source else 0
        generated = {
            AgentRole.OPPORTUNITY_HUNTER: recommendations.get("generated_at"),
            AgentRole.PORTFOLIO_MANAGER: portfolio.get("generated_at"),
            AgentRole.COPY_TRADER: copy_data.get("generated_at"),
        }[role]
        quote_age = max(0, time.time() - float(str(generated or time.time())))
        proposal, arbitration = coordinator.ask(
            AgentRecord(agent_id, role),
            {
                "mode": "shadow",
                "strategy_research": {
                    "status": "RESEARCH_ONLY",
                    "lessons": [
                        "Repeated tops are a hypothesis; require a closed-candle support break.",
                        "A failed retest with bearish engulfing strengthens a bearish review.",
                        "Time near a peak and volatility can adjust review levels; elapsed time alone is not a sell signal.",
                        "Half-life decays old evidence; it does not predict token lifespan or rebound probability.",
                        "A breakout with volume permits add review, not automatic averaging or a buy.",
                    ],
                    "constraint": "Do not use unvalidated research as execution authority; existing risk checks govern trades.",
                },
                "capital": {
                    "cash_usd": account.cash_usd,
                    "equity_usd": account.equity_usd,
                    "maximum_order_usd": 5,
                    "maximum_open_positions": 2,
                },
                "recovery_reviews": candidate_reviews if role is AgentRole.OPPORTUNITY_HUNTER else {},
                "hunter_position_reviews": shadow_reviews if role is AgentRole.OPPORTUNITY_HUNTER else [],
                **context,
            },
            RiskSnapshot(
                mode="shadow",
                equity_usd=account.equity_usd,
                daily_realized_pnl_usd=book.daily_realized_pnl(agent_id),
                open_positions=account.open_positions,
                liquidity_usd=liquidity,
                quote_age_seconds=quote_age,
            ),
        )
        entry_review = candidate_reviews.get(proposal.mint) if role is AgentRole.OPPORTUNITY_HUNTER else None
        if role is AgentRole.OPPORTUNITY_HUNTER and proposal.action is TradeAction.BUY:
            watched_candidates = context.get("watched_candidates")
            selected = next(
                (
                    item
                    for item in (watched_candidates if isinstance(watched_candidates, list) else [])
                    if isinstance(item, dict) and item.get("mint") == proposal.mint
                ),
                None,
            )
            if selected is None:
                arbitration = Arbitration(False, 0, ("buy mint lacks a fresh watched quote",))
            else:
                entry_review = _hunter_entry_review(selected)
                # The live trial's arbiter limits (daily loss 10% of a fixed
                # $30, impact, liquidity, quote age), in shadow mode. Before
                # this, the shadow used the generic 3%-of-current-equity daily
                # limit (~$0.84): one bad hour froze it for the rest of the
                # UTC day while live would have kept trading.
                arbitration = hunter_shadow_arbiter.evaluate(
                    proposal,
                    RiskSnapshot(
                        mode="shadow", equity_usd=HUNTER_EQUITY_USD,
                        daily_realized_pnl_usd=book.daily_realized_pnl(agent_id),
                        open_positions=account.open_positions,
                        liquidity_usd=float(selected.get("liquidity_usd") or 0),
                        quote_age_seconds=max(0, time.time() - float(selected["quoted_at"])),
                    ),
                )
                if entry_review["state"] != "BUY_READY":
                    arbitration = Arbitration(False, 0, tuple(entry_review["reasons"]) + arbitration.reasons)
            # Re-entry rule shared with the live trial: after repeated
            # losses a mint waits until its price reclaims where the losing
            # streak began (reentry_block_reason).
            quote_row = selected or {}
            blocked = reentry_block_reason(
                book.sell_history(
                    agent_id, proposal.mint,
                    price_currency=str(quote_row.get("price_currency") or ""),
                ),
                float(quote_row.get("price") or 0),
            )
            if blocked is None:
                cooldown = hunter_reentry_cooldown_minutes()
                if cooldown > 0:
                    blocked = reentry_cooldown_reason(
                        last_exit_epoch(
                            (book.load() or {}).get("agents", {})
                            .get(agent_id, {}).get("completed_trades", []),
                            proposal.mint),
                        time.time(), cooldown)
            if blocked is not None:
                arbitration = Arbitration(
                    False, 0, (f"re-entry block: {blocked}",) + arbitration.reasons
                )
        elif role is AgentRole.COPY_TRADER and proposal.action is TradeAction.BUY:
            # Same paper guards as hunter-v1 on a copy: the shared loss-streak
            # re-entry rule, the post-exit cooldown, and no entry into a token
            # whose last ~30 seconds were violent (unknown never blocks).
            copy_quote = fresh_quotes.get(proposal.mint) or {}
            blocked = reentry_block_reason(
                book.sell_history(
                    agent_id, proposal.mint,
                    price_currency=str(copy_quote.get("price_currency") or ""),
                ),
                float(copy_quote.get("price") or 0),
            )
            if blocked is None and hunter_reentry_cooldown_minutes() > 0:
                blocked = reentry_cooldown_reason(
                    last_exit_epoch(
                        (book.load() or {}).get("agents", {}).get(agent_id, {})
                        .get("completed_trades", []), proposal.mint),
                    time.time(), hunter_reentry_cooldown_minutes())
            if blocked is None:
                vol_limit = _env_float_cli("COPY_RULE_MAX_VOLATILITY_PCT", 10.0)
                vol = (recent_volatility(
                    os.getenv("FAST_PRICES_DB", "launch_guard_fast_prices.db"),
                    proposal.mint, time.time()) if vol_limit > 0 else None)
                if vol is not None and vol >= vol_limit:
                    blocked = f"30-second volatility {vol:.1f}% (limit {vol_limit:g}%)"
            if blocked is not None:
                arbitration = Arbitration(
                    False, 0, (f"copy block: {blocked}",) + arbitration.reasons)
        if proposal.action is TradeAction.REBUY and not any(
            item.get("decision") == "REBUY REVIEW"
            and item.get("token_address") == proposal.mint
            for item in reviews
        ):
            arbitration = Arbitration(False, 0, ("no confirmed net-loss rebound review for this mint",))
        shadow_position = None
        shadow_fill = None
        if (proposal.action is TradeAction.BUY and arbitration.approved
                and proposal.mint not in fresh_quotes):
            # Hunter's own buy path already filters this earlier (a watched
            # quote is required before arbitration runs at all); this is the
            # backstop for any other BUY-capable role - e.g. copy-v1, whose
            # proposed mint can age off the board between its own signal
            # firing and this cycle's quote refresh.
            arbitration = Arbitration(
                False, 0, ("buy mint lacks a fresh watched quote",)
            )
        if arbitration.approved and proposal.action is TradeAction.BUY:
            selected = fresh_quotes[proposal.mint]
            price = float(selected["price"])
            if role is AgentRole.COPY_TRADER and proposal.mint in copy_fill_price:
                price = copy_fill_price[proposal.mint]
            shadow_position = book.reserve_shadow_buy(
                agent_id=agent_id,
                mint=proposal.mint,
                symbol=str(selected.get("symbol") or proposal.mint[:8]),
                amount_usd=arbitration.approved_usd,
                entry_price=price,
                price_currency=str(selected.get("price_currency") or "UNKNOWN"),
                entry_liquidity_usd=float(selected.get("liquidity_usd") or 0),
                pair_address=selected.get("pair_address"),
                pair_created_at_ms=selected.get("pair_created_at_ms"),
            )
            shadow_fill = {"action": "BUY", "mint": proposal.mint, "amount_usd": arbitration.approved_usd}
        updated_account = {row.agent_id: row for row in book.accounts()}[agent_id]
        results.append(
            {
                "agent_id": agent_id,
                "role": role.value,
                "input_available": bool(source or reviews),
                "proposal": {
                    "action": proposal.action.value,
                    "mint": proposal.mint,
                    "requested_usd": proposal.requested_usd,
                    "confidence": proposal.confidence,
                    "thesis": proposal.thesis,
                    "evidence": list(proposal.evidence),
                    "leader_wallet": proposal.leader_wallet,
                },
                "arbitration": {
                    "approved": arbitration.approved,
                    "approved_usd": arbitration.approved_usd,
                    "reasons": list(arbitration.reasons),
                },
                "shadow_position": shadow_position,
                "recovery_review": entry_review,
                "shadow_fill": shadow_fill,
                "shadow_balance": {
                    "cash_usd": updated_account.cash_usd,
                    "reserved_usd": updated_account.reserved_usd,
                    "equity_usd": updated_account.equity_usd,
                    "open_positions": updated_account.open_positions,
                },
            }
        )
    output = {
        "mode": "shadow",
        "live_execution": False,
        "generated_at": time.time(),
        "agents": results,
        "hunter_candidate_reviews": candidate_reviews,
        "hunter_position_reviews": shadow_reviews,
        "capital": book.public_status(),
    }
    log_path = Path(os.getenv("AGENT_DECISION_LOG_PATH", "launch_guard_agent_decisions.jsonl"))
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(output, sort_keys=True) + "\n")
    return output


def main() -> None:
    args = build_parser().parse_args()
    load_dotenv()
    capital_path = os.getenv(
        "AGENT_CAPITAL_PATH", "launch_guard_agent_capital.json"
    )
    book = CapitalBook(capital_path)
    try:
        if args.initialize_capital is not None:
            book.initialize(args.initialize_capital)
            result = book.public_status()
        elif args.capital_status:
            result = book.public_status()
        elif args.shadow_performance:
            result = book.performance()
        elif args.funnel_report:
            result = funnel_report()
        elif args.live_trial_status or args.live_trial_stop or args.live_trial_report:
            from .live_trial_ledger import LiveTrialLedger

            path = Path(os.getenv("AGENT_LIVE_TRIAL_LEDGER_PATH", "launch_guard_live_trial.sqlite"))
            if args.live_trial_stop or path.exists():
                ledger = LiveTrialLedger(path)
                try:
                    if args.live_trial_stop:
                        ledger.stop()
                    result = ledger.report() if args.live_trial_report else ledger.status()
                finally:
                    ledger.close()
            else:
                result = {"status": "NOT_STARTED", "agents": {}}
        elif args.shadow_once:
            model: AgentModel | None = HunterRulesModel()
            result = shadow_once(model, book)
        elif args.shadow_portfolio_sell_once:
            model = OpenAIProposalModel() if _priced_sell_signal(_read_json(os.getenv("PORTFOLIO_SNAPSHOT_PATH", "launch_guard_portfolio.json")).get("signals")) else None
            result = shadow_once(model, book, portfolio_sell_only=True)
        elif args.shadow_core_once:
            model = HunterRulesModel()
            result = shadow_once(model, book, core_only=True)
        elif args.shadow_core_loop:
            book.accounts()
            shadow_core_loop(book)
            return
        elif args.live_test_preflight or args.live_test_execute:
            from .agent_live_test import run_live_canary

            result = asyncio.run(
                run_live_canary(
                    execute=args.live_test_execute,
                    confirmation=args.confirm,
                )
            )
        else:
            model = OpenAIProposalModel()
            result = connection_test(model) if args.test_api else paper_demo(model)
    except OpenAIError as exc:
        raise SystemExit(friendly_api_error(exc)) from None
    except (ValueError, RuntimeError) as exc:
        raise SystemExit(str(exc)) from exc
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
