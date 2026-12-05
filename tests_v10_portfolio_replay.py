"""Synchronized portfolio replay and shared risk-budget tests."""
from decimal import Decimal
import unittest

from elite_trader_v10.portfolio_replay import PortfolioReplayRunner
from elite_trader_v10.replay import ReplayInputError
from elite_trader_v10.risk import RiskConfig
from elite_trader_v10.strategies import StrategyDefinition, StrategyRegistry


INTERVAL = 300_000
START = 1_800_000_000_000


def candles(count=65):
    rows = []
    for i in range(count):
        opened = START + i * INTERVAL
        rows.append({
            "open_time_ms": opened,
            "close_time_ms": opened + INTERVAL - 1,
            "open": Decimal("100"),
            "high": Decimal("101"),
            "low": Decimal("99"),
            "close": Decimal("100"),
            "volume": Decimal("100"),
            "quote_volume": Decimal("10000"),
        })
    return rows


def always_long(context, regime):
    return "LONG", Decimal("0.8"), ("PORTFOLIO_TEST",)


def runner(**kwargs):
    registry = StrategyRegistry([
        StrategyDefinition(
            "portfolio_test_long", "1", always_long,
            family="test", description="deterministic portfolio replay test",
        )
    ])
    return PortfolioReplayRunner(registry=registry, **kwargs)


class PortfolioReplayRunnerTests(unittest.TestCase):
    def test_shared_slot_limit_ranks_candidates_across_symbols(self):
        result = runner(max_open_positions=1).run(
            {"ETHUSDT": candles(), "BTCUSDT": candles()}, timeframe="5m"
        )
        self.assertEqual(result.max_open_positions_observed, 1, repr(result.rejection_reasons))
        self.assertEqual(result.trade_count, 1, repr(result.rejection_reasons))
        self.assertGreaterEqual(result.rejected_entry_count, 1)
        self.assertTrue(any("PORTFOLIO_SLOT_UNAVAILABLE" in x for x in result.rejection_reasons))
        self.assertEqual(result.trades[0].evidence.symbol, "BTCUSDT")

    def test_shared_equity_reconciles_to_net_trade_evidence(self):
        result = runner(max_open_positions=2).run(
            {"BTCUSDT": candles(), "ETHUSDT": candles()}, timeframe="5m"
        )
        net = sum((trade.evidence.net_pnl for trade in result.trades), Decimal("0"))
        self.assertLessEqual(
            abs(result.ending_equity - (result.initial_equity + net)),
            Decimal("1e-24"),
        )
        self.assertLessEqual(result.max_open_positions_observed, 2)
        self.assertTrue(all(trade.evidence.risk_amount > 0 for trade in result.trades))

    def test_correlation_limit_is_enforced_by_risk_governor(self):
        config = RiskConfig(initial_balance=Decimal("100"), correlation_limit=1)
        result = runner(
            risk_config=config,
            max_open_positions=2,
            correlation_groups={"BTCUSDT": "majors", "ETHUSDT": "majors"},
        ).run(
            {"BTCUSDT": candles(), "ETHUSDT": candles()}, timeframe="5m"
        )
        self.assertEqual(result.trade_count, 1, repr(result.rejection_reasons))
        self.assertTrue(any("CORRELATION_POSITION_LIMIT" in x for x in result.rejection_reasons), repr(result.rejection_reasons))

    def test_insufficient_risk_budget_rejects_entries_below_exchange_minimum(self):
        config = RiskConfig(
            initial_balance=Decimal("100"),
            risk_per_trade_pct=Decimal("0.0001"),
        )
        result = runner(risk_config=config).run(
            {"BTCUSDT": candles()}, timeframe="5m"
        )
        self.assertEqual(result.trade_count, 0)
        self.assertTrue(any("BELOW_MINIMUM_NOTIONAL" in x for x in result.rejection_reasons))

    def test_funding_cash_flow_is_shared_portfolio_pnl(self):
        rows = candles()
        funding = [{
            "funding_time_ms": rows[60]["open_time_ms"],
            "funding_rate": Decimal("0.001"),
            "mark_price": Decimal("100"),
        }]
        result = runner(taker_fee_rate="0", slippage_bps="0").run(
            {"BTCUSDT": rows},
            timeframe="5m",
            funding_by_symbol={"BTCUSDT": funding},
        )
        self.assertEqual(result.trade_count, 1, repr(result.rejection_reasons))
        expected_funding = -(
            result.trades[0].quantity * Decimal("100") * Decimal("0.001")
        )
        self.assertEqual(result.trades[0].funding, expected_funding)
        self.assertEqual(
            result.ending_equity,
            result.initial_equity + result.trades[0].evidence.net_pnl,
        )

    def test_unsynchronized_symbol_histories_are_rejected(self):
        eth = candles()
        eth[55]["open_time_ms"] += INTERVAL
        eth[55]["close_time_ms"] += INTERVAL
        with self.assertRaises(ReplayInputError):
            runner().run(
                {"BTCUSDT": candles(), "ETHUSDT": eth},
                timeframe="5m",
            )

    def test_correlation_limit_requires_explicit_group_metadata(self):
        config = RiskConfig(initial_balance=Decimal("100"), correlation_limit=1)
        with self.assertRaises(ReplayInputError):
            runner(risk_config=config).run(
                {"BTCUSDT": candles(), "ETHUSDT": candles()},
                timeframe="5m",
            )


if __name__ == "__main__":
    unittest.main()
