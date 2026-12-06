"""Tests for immutable v10 risk controls."""
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import unittest

from elite_trader_v10.risk import (
    OpenPositionRisk,
    RiskConfig,
    RiskGovernor,
)


class RiskGovernorTests(unittest.TestCase):
    def test_naive_risk_timestamp_is_rejected(self):
        governor = RiskGovernor()
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            governor.update_equity("100", at=datetime(2026, 12, 5, 12, 0))

    def test_default_profile_matches_approved_paper_limits_and_is_immutable(self):
        config = RiskConfig()
        self.assertEqual(config.initial_balance, __import__("decimal").Decimal("100"))
        self.assertEqual(config.risk_per_trade_pct, __import__("decimal").Decimal("0.0035"))
        self.assertEqual(config.max_portfolio_stop_risk_pct, __import__("decimal").Decimal("0.05"))
        self.assertEqual(config.max_daily_loss_pct, __import__("decimal").Decimal("0.50"))
        self.assertEqual(config.emergency_drawdown_pct, __import__("decimal").Decimal("0.15"))
        self.assertEqual(config.max_leverage, __import__("decimal").Decimal("3"))
        self.assertEqual(config.max_daily_trades, 0)
        self.assertEqual(config.max_same_symbol, 0)
        self.assertEqual(config.correlation_limit, 0)
        with self.assertRaises(FrozenInstanceError):
            config.risk_per_trade_pct = __import__("decimal").Decimal("0.5")

    def test_approved_long_and_short_decisions_respect_all_risk_budgets(self):
        config = RiskConfig(
            initial_balance="1000",
            risk_per_trade_pct="0.01",
            max_portfolio_stop_risk_pct="0.05",
            max_leverage="3",
            min_notional="5",
        )
        for side, stop in (("LONG", "95"), ("SHORT", "105")):
            with self.subTest(side=side):
                governor = RiskGovernor(config)
                decision = governor.approve_entry(
                    symbol="BTCUSDT",
                    side=side,
                    entry_price="100",
                    stop_price=stop,
                    equity="1000",
                    open_positions=[
                        OpenPositionRisk("ETHUSDT", "20", "1500")
                    ],
                    requested_notional="500",
                    estimated_entry_fee_rate="0.001",
                    estimated_exit_fee_rate="0.001",
                )
                self.assertTrue(decision.approved)
                self.assertLessEqual(
                    decision.total_risk_usdt, decision.per_trade_budget_usdt
                )
                self.assertLessEqual(
                    Decimal("20") + decision.total_risk_usdt,
                    Decimal("50"),
                )
                self.assertLessEqual(
                    Decimal("1500") + decision.notional_usdt,
                    Decimal("3000"),
                )

    def test_risk_governor_rejects_nonfinite_notional_and_invalid_fee_or_open_risk(self):
        governor = RiskGovernor()
        base = dict(
            symbol="BTCUSDT", side="LONG", entry_price="100",
            stop_price="95", equity="1000",
        )
        for invalid in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(requested_notional=invalid):
                with self.assertRaisesRegex(ValueError, "finite"):
                    governor.approve_entry(**base, requested_notional=invalid)
        for invalid_fee in ("-0.001", "0.0101", "NaN"):
            with self.subTest(fee=invalid_fee):
                with self.assertRaises(ValueError):
                    governor.approve_entry(
                        **base, estimated_entry_fee_rate=invalid_fee
                    )
        for positions in (
            [{"risk_usdt": "-1", "notional_usdt": "0"}],
            [{"risk_usdt": "0", "notional_usdt": "NaN"}],
        ):
            with self.subTest(open_positions=positions):
                with self.assertRaises(ValueError):
                    governor.approve_entry(**base, open_positions=positions)

    def test_per_trade_risk_caps_requested_notional(self):
        governor = RiskGovernor()
        decision = governor.approve_entry(
            symbol="btcusdt",
            side="LONG",
            entry_price="100",
            stop_price="98",
            equity="100",
            requested_notional="100",
        )
        self.assertTrue(decision.approved)
        self.assertEqual(decision.reason, "APPROVED_CAPPED")
        self.assertEqual(decision.notional_usdt, __import__("decimal").Decimal("17.5"))
        self.assertEqual(decision.quantity, __import__("decimal").Decimal("0.175"))
        self.assertEqual(decision.stop_risk_usdt, __import__("decimal").Decimal("0.35"))
        self.assertTrue(decision.capped)

    def test_fee_estimates_are_reserved_inside_trade_risk_budget(self):
        decision = RiskGovernor().approve_entry(
            symbol="BTCUSDT",
            side="LONG",
            entry_price="100",
            stop_price="98",
            equity="100",
            estimated_entry_fee_rate="0.0005",
            estimated_exit_fee_rate="0.0005",
        )
        self.assertTrue(decision.approved)
        self.assertGreater(decision.estimated_cost_usdt, 0)
        self.assertLess(decision.notional_usdt, __import__("decimal").Decimal("17.5"))
        self.assertLessEqual(
            decision.total_risk_usdt, decision.per_trade_budget_usdt
        )
        self.assertEqual(
            decision.total_risk_usdt,
            decision.stop_risk_usdt + decision.estimated_cost_usdt,
        )

    def test_portfolio_stop_risk_budget_reduces_new_position(self):
        governor = RiskGovernor()
        decision = governor.approve_entry(
            symbol="BTCUSDT",
            side="LONG",
            entry_price="100",
            stop_price="98",
            equity="100",
            open_positions=[OpenPositionRisk("ETHUSDT", "4.9", "0")],
            requested_notional="100",
        )
        self.assertTrue(decision.approved)
        self.assertEqual(decision.notional_usdt, __import__("decimal").Decimal("5"))
        self.assertEqual(decision.stop_risk_usdt, __import__("decimal").Decimal("0.1"))
        self.assertEqual(decision.portfolio_remaining_risk_usdt, __import__("decimal").Decimal("0.10"))

    def test_open_position_risk_missing_field_fails_closed(self):
        governor = RiskGovernor()
        with self.assertRaisesRegex(ValueError, "missing risk_usdt"):
            governor.approve_entry(
                symbol="BTCUSDT",
                side="LONG",
                entry_price="100",
                stop_price="98",
                equity="100",
                open_positions=[{"symbol": "ETHUSDT"}],
            )

    def test_leverage_cap_is_independent_of_stop_risk_cap(self):
        config = RiskConfig(
            initial_balance="100",
            risk_per_trade_pct="0.5",
            max_portfolio_stop_risk_pct="0.8",
            max_daily_loss_pct="0.9",
            emergency_drawdown_pct="0.9",
            max_leverage="3",
            min_notional="5",
        )
        decision = RiskGovernor(config).approve_entry(
            symbol="BTCUSDT",
            side="LONG",
            entry_price="100",
            stop_price="99",
            equity="100",
        )
        self.assertTrue(decision.approved)
        self.assertEqual(decision.notional_usdt, __import__("decimal").Decimal("300"))
        self.assertEqual(decision.leverage, __import__("decimal").Decimal("3"))

    def test_leverage_cap_applies_to_combined_open_and_new_notional(self):
        config = RiskConfig(
            initial_balance="100",
            risk_per_trade_pct="0.5",
            max_portfolio_stop_risk_pct="0.8",
            max_daily_loss_pct="0.9",
            emergency_drawdown_pct="0.9",
            max_leverage="3",
            min_notional="5",
        )
        decision = RiskGovernor(config).approve_entry(
            symbol="BTCUSDT",
            side="LONG",
            entry_price="100",
            stop_price="99",
            equity="100",
            open_positions=[OpenPositionRisk("ETHUSDT", "0", "250")],
            requested_notional="100",
        )
        self.assertTrue(decision.approved, decision.reason)
        self.assertEqual(decision.notional_usdt, __import__("decimal").Decimal("50"))
        self.assertEqual(decision.leverage, __import__("decimal").Decimal("0.5"))

    def test_leverage_cap_counts_generator_open_positions(self):
        config = RiskConfig(
            initial_balance="100",
            risk_per_trade_pct="0.5",
            max_portfolio_stop_risk_pct="0.8",
            max_daily_loss_pct="0.9",
            emergency_drawdown_pct="0.9",
            max_leverage="3",
            min_notional="5",
        )
        open_positions = iter([OpenPositionRisk("ETHUSDT", "0", "250")])
        decision = RiskGovernor(config).approve_entry(
            symbol="BTCUSDT",
            side="LONG",
            entry_price="100",
            stop_price="99",
            equity="100",
            open_positions=open_positions,
            requested_notional="100",
        )
        self.assertTrue(decision.approved, decision.reason)
        self.assertEqual(decision.notional_usdt, __import__("decimal").Decimal("50"))

    def test_risk_governor_rejects_wrong_config_type_instead_of_using_defaults(self):
        with self.assertRaisesRegex(TypeError, "config must be a RiskConfig"):
            RiskGovernor({})
        with self.assertRaisesRegex(TypeError, "config must be a RiskConfig"):
            RiskGovernor(False)
        self.assertEqual(RiskGovernor(None).config, RiskConfig())

    def test_emergency_drawdown_latches_until_operator_reset(self):
        governor = RiskGovernor()
        now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        status = governor.update_equity("85", at=now)
        self.assertTrue(status.emergency_stop_latched)
        self.assertFalse(status.new_entries_allowed)

        with self.assertRaises(RuntimeError):
            governor.reset_emergency_stop(operator_approved=True)
        recovered = governor.update_equity("100", at=now.replace(minute=1))
        self.assertTrue(recovered.emergency_stop_latched)
        with self.assertRaises(PermissionError):
            governor.reset_emergency_stop()
        for invalid_approval in (1, "yes", object()):
            with self.subTest(approval=invalid_approval):
                with self.assertRaises(PermissionError):
                    governor.reset_emergency_stop(operator_approved=invalid_approval)
        governor.reset_emergency_stop(operator_approved=True)
        self.assertFalse(governor.emergency_stop_latched)

    def test_non_positive_equity_on_new_utc_day_keeps_risk_state_restorable(self):
        config = RiskConfig(
            initial_balance="100",
            max_daily_loss_pct="0.50",
            emergency_drawdown_pct="1.0",
        )
        governor = RiskGovernor(config)
        day_one = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        governor.update_equity("100", at=day_one)
        day_two = datetime(2026, 12, 6, 0, 1, tzinfo=timezone.utc)
        status = governor.update_equity("-1", at=day_two)
        self.assertEqual(governor.daily_start_equity, Decimal("100"))
        self.assertTrue(status.daily_loss_paused)
        self.assertTrue(status.emergency_stop_latched)

        recovered = RiskGovernor(config)
        recovered.restore_state(governor.state_dict())
        self.assertEqual(recovered.daily_start_equity, Decimal("100"))
        self.assertTrue(recovered.daily_loss_paused)
        self.assertTrue(recovered.emergency_stop_latched)

    def test_daily_loss_pause_resets_on_new_utc_day_but_emergency_latch_does_not(self):
        config = RiskConfig(
            initial_balance="100",
            max_daily_loss_pct="0.10",
            emergency_drawdown_pct="0.90",
        )
        governor = RiskGovernor(config)
        day_one = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        paused = governor.update_equity("89", at=day_one)
        self.assertTrue(paused.daily_loss_paused)
        self.assertFalse(paused.emergency_stop_latched)

        next_day = datetime(2026, 12, 6, 0, 1, tzinfo=timezone.utc)
        reset = governor.update_equity("90", at=next_day)
        self.assertFalse(reset.daily_loss_paused)
        self.assertEqual(reset.daily_start_equity, __import__("decimal").Decimal("90"))

    def test_same_timestamp_equity_update_cannot_improve_risk_reference(self):
        governor = RiskGovernor(RiskConfig(initial_balance="1000"))
        baseline_at = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        governor.update_equity("1000", at=baseline_at)
        at = baseline_at.replace(minute=1)
        first = governor.update_equity("900", at=at)
        improved_same_time = governor.update_equity("1000", at=at)
        self.assertEqual(first.current_equity, Decimal("900"))
        self.assertEqual(improved_same_time.current_equity, Decimal("900"))
        self.assertEqual(improved_same_time.daily_loss_pct, Decimal("0.1"))
        reduced_same_time = governor.update_equity("800", at=at)
        self.assertEqual(reduced_same_time.current_equity, Decimal("800"))
        later_improvement_same_time = governor.update_equity("950", at=at)
        self.assertEqual(later_improvement_same_time.current_equity, Decimal("800"))

    def test_restore_rejects_daily_start_equity_above_lifetime_peak(self):
        governor = RiskGovernor()
        state = governor.state_dict()
        state.update({
            "current_equity": "90",
            "peak_equity": "100",
            "daily_start_equity": "101",
            "utc_day": "2026-12-05",
            "last_update_at": "2026-12-05T12:00:00Z",
        })
        with self.assertRaisesRegex(ValueError, "equity references are invalid"):
            governor.restore_state(state)

    def test_entry_sizing_uses_latest_equity_when_request_timestamp_is_stale(self):
        governor = RiskGovernor()
        newest = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        governor.update_equity("90", at=newest)
        decision = governor.approve_entry(
            symbol="BTCUSDT",
            side="LONG",
            entry_price="100",
            stop_price="98",
            equity="120",
            at=datetime(2026, 12, 5, 11, 59, tzinfo=timezone.utc),
        )
        self.assertTrue(decision.approved, decision.reason)
        self.assertEqual(decision.per_trade_budget_usdt, __import__("decimal").Decimal("0.315"))
        self.assertEqual(decision.notional_usdt, __import__("decimal").Decimal("15.75"))

    def test_older_equity_update_is_ignored_even_after_restart(self):
        original = RiskGovernor()
        newest = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        original.update_equity("95", at=newest)
        state = original.state_dict()
        self.assertEqual(state["last_update_at"], "2026-12-05T12:00:00.000000Z")

        restored = RiskGovernor()
        restored.restore_state(state)
        stale = restored.update_equity(
            "120", at=datetime(2026, 12, 5, 11, 59, tzinfo=timezone.utc)
        )
        self.assertEqual(stale.current_equity, __import__("decimal").Decimal("95"))
        self.assertEqual(stale.peak_equity, __import__("decimal").Decimal("100"))
        self.assertEqual(stale.daily_loss_pct, __import__("decimal").Decimal("0.05"))

    def test_out_of_order_timestamp_cannot_reset_daily_loss_pause(self):
        config = RiskConfig(
            initial_balance="100",
            max_daily_loss_pct="0.10",
            emergency_drawdown_pct="0.90",
        )
        governor = RiskGovernor(config)
        day_two = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
        paused = governor.update_equity("89", at=day_two)
        self.assertTrue(paused.daily_loss_paused)

        older_timestamp = datetime(2026, 12, 5, 23, 59, tzinfo=timezone.utc)
        stale = governor.update_equity("95", at=older_timestamp)
        self.assertTrue(stale.daily_loss_paused)
        self.assertEqual(stale.utc_day, "2026-12-06")
        self.assertEqual(stale.daily_start_equity, __import__("decimal").Decimal("100"))
        self.assertEqual(stale.current_equity, __import__("decimal").Decimal("89"))

    def test_zero_count_caps_mean_unlimited_within_risk_budget(self):
        governor = RiskGovernor()
        decision = governor.approve_entry(
            symbol="BTCUSDT",
            side="LONG",
            entry_price="100",
            stop_price="98",
            equity="100",
            daily_trade_count=500,
            same_symbol_open_count=500,
            correlated_open_count=500,
        )
        self.assertTrue(decision.approved)

    def test_nonzero_count_caps_are_enforced_when_configured(self):
        config = RiskConfig(
            max_daily_trades=10,
            max_same_symbol=2,
            correlation_limit=3,
        )
        governor = RiskGovernor(config)
        common = dict(
            symbol="BTCUSDT",
            side="LONG",
            entry_price="100",
            stop_price="98",
            equity="100",
        )
        self.assertEqual(
            governor.approve_entry(
                **common, daily_trade_count=10,
                same_symbol_open_count=0, correlated_open_count=0,
            ).reason,
            "DAILY_TRADE_COUNT_LIMIT",
        )
        self.assertEqual(
            governor.approve_entry(
                **common, daily_trade_count=0,
                same_symbol_open_count=2, correlated_open_count=0,
            ).reason,
            "SAME_SYMBOL_POSITION_LIMIT",
        )
        self.assertEqual(
            governor.approve_entry(
                **common, daily_trade_count=0,
                same_symbol_open_count=0, correlated_open_count=3,
            ).reason,
            "CORRELATION_POSITION_LIMIT",
        )

    def test_configured_count_cap_fails_closed_without_count_data(self):
        config = RiskConfig(max_daily_trades=10)
        decision = RiskGovernor(config).approve_entry(
            symbol="BTCUSDT",
            side="LONG",
            entry_price="100",
            stop_price="98",
            equity="100",
        )
        self.assertFalse(decision.approved)
        self.assertEqual(decision.reason, "COUNT_DATA_UNAVAILABLE")

    def test_wrong_side_stop_is_rejected(self):
        decision = RiskGovernor().approve_entry(
            symbol="BTCUSDT",
            side="LONG",
            entry_price="100",
            stop_price="101",
            equity="100",
        )
        self.assertFalse(decision.approved)
        self.assertEqual(decision.reason, "STOP_ON_WRONG_SIDE")

    def test_risk_latch_and_equity_references_survive_state_restore(self):
        config = RiskConfig()
        original = RiskGovernor(config)
        original.update_equity(
            "85",
            at=datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc),
        )
        state = original.state_dict()

        restored = RiskGovernor(config)
        restored.restore_state(state)
        status = restored.update_equity(
            "100",
            at=datetime(2026, 12, 5, 13, 0, tzinfo=timezone.utc),
        )
        self.assertTrue(status.emergency_stop_latched)
        self.assertEqual(status.peak_equity, __import__("decimal").Decimal("100"))
        self.assertEqual(status.current_equity, __import__("decimal").Decimal("100"))


    def test_restore_state_cannot_clear_active_risk_latches(self):
        config = RiskConfig(
            emergency_drawdown_pct="0.10",
            max_daily_loss_pct="0.02",
        )
        start = datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc)
        safe = RiskGovernor(config)
        safe.update_equity("100", at=start)
        older_safe_state = safe.state_dict()

        governor = RiskGovernor(config)
        active = governor.update_equity("80", at=start + timedelta(hours=1))
        self.assertTrue(active.emergency_stop_latched)
        self.assertTrue(active.daily_loss_paused)

        governor.restore_state(older_safe_state)
        restored = governor.state_dict()
        self.assertTrue(restored["emergency_stop_latched"])
        self.assertTrue(restored["daily_loss_paused"])

        next_day = governor.update_equity(
            "100", at=start + timedelta(days=1)
        )
        self.assertTrue(next_day.emergency_stop_latched)
        self.assertFalse(next_day.daily_loss_paused)
if __name__ == "__main__":
    unittest.main(verbosity=2)
