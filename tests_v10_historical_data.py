"""Public historical kline pagination and provenance tests."""
from datetime import datetime, timezone
import unittest

from elite_trader_v10.market_data import BinanceUsdMMarketData
from elite_trader_v10.historical_data import HistoricalDataError, HistoricalKlineFetcher, HistoricalFundingFetcher, HistoricalResearchJob
from elite_trader_v10.replay import OHLCVReplayRunner
from elite_trader_v10.portfolio_replay import PortfolioReplayRunner
from elite_trader_v10.strategies import StrategyDefinition, StrategyRegistry
from decimal import Decimal
import json


INTERVAL = 300_000
START = 1_800_000_000_000


def raw_rows(count=5):
    rows = []
    for index in range(count):
        opened = START + index * INTERVAL
        closed = opened + INTERVAL - 1
        rows.append([
            opened, "100", "101", "99", "100", "10", closed,
            "1000", 20, "5", "500", "0",
        ])
    return rows


class FakeClient:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []
        self.funding_rows = []
        self.funding_calls = []

    def futures_klines(self, **kwargs):
        self.calls.append(dict(kwargs))
        selected = [
            row for row in self.rows
            if row[0] >= kwargs["startTime"] and row[0] <= kwargs["endTime"]
        ]
        return selected[:kwargs["limit"]]

    def futures_funding_rate(self, **kwargs):
        self.funding_calls.append(dict(kwargs))
        selected = [
            row for row in self.funding_rows
            if row["fundingTime"] >= kwargs["startTime"]
            and row["fundingTime"] <= kwargs["endTime"]
        ]
        return selected[:kwargs["limit"]]


def funding_rows(count=5):
    return [
        {
            "symbol": "BTCUSDT",
            "fundingTime": START + index * INTERVAL,
            "fundingRate": "0.001",
            "markPrice": "100",
            "rateType": "Regular",
        }
        for index in range(count)
    ]


def fetcher(rows):
    return HistoricalKlineFetcher(BinanceUsdMMarketData(client=FakeClient(rows)))


class HistoricalKlineFetcherTests(unittest.TestCase):
    def test_fetch_paginates_and_records_provenance_fingerprint(self):
        client = FakeClient(raw_rows(5))
        source = HistoricalKlineFetcher(BinanceUsdMMarketData(client=client))
        now = datetime.fromtimestamp((START + 10 * INTERVAL) / 1000, tz=timezone.utc)
        dataset = source.fetch(
            "btcusdt", "5m", start_time_ms=START,
            end_time_ms=START + 5 * INTERVAL - 1,
            page_limit=2, max_candles=10, now=now,
        )
        self.assertEqual(dataset.symbol, "BTCUSDT")
        self.assertEqual(dataset.timeframe, "5m")
        self.assertEqual(len(dataset.candles), 5)
        self.assertEqual(dataset.actual_start_ms, START)
        self.assertEqual(dataset.actual_end_ms, START + 5 * INTERVAL - 1)
        self.assertEqual(len(client.calls), 3)
        self.assertEqual(dataset.source, "binance_usdm_public_futures_klines")
        self.assertEqual(len(dataset.fingerprint), 64)
        self.assertTrue(all(row["is_closed"] for row in dataset.candles))
        self.assertEqual(dataset.fingerprint, source.fetch(
            "BTCUSDT", "5m", start_time_ms=START,
            end_time_ms=START + 5 * INTERVAL - 1,
            page_limit=2, max_candles=10, now=now,
        ).fingerprint)

    def test_gap_and_duplicate_candles_are_rejected(self):
        rows = raw_rows(4)
        rows[2][0] += INTERVAL
        rows[2][6] += INTERVAL
        now = datetime.fromtimestamp((START + 10 * INTERVAL) / 1000, tz=timezone.utc)
        with self.assertRaises(HistoricalDataError):
            fetcher(rows).fetch(
                "BTCUSDT", "5m", start_time_ms=START,
                end_time_ms=START + 10 * INTERVAL, now=now,
            )
        rows = raw_rows(3)
        rows[1] = list(rows[0])
        with self.assertRaises(HistoricalDataError):
            fetcher(rows).fetch(
                "BTCUSDT", "5m", start_time_ms=START,
                end_time_ms=START + 10 * INTERVAL, now=now,
            )

    def test_unfinished_candle_is_rejected(self):
        rows = raw_rows(2)
        now = datetime.fromtimestamp((rows[-1][6]) / 1000, tz=timezone.utc)
        with self.assertRaises(HistoricalDataError):
            fetcher(rows).fetch(
                "BTCUSDT", "5m", start_time_ms=START,
                end_time_ms=rows[-1][6], now=now,
            )

    def test_candle_crossing_requested_end_is_excluded(self):
        rows = raw_rows(3)
        now = datetime.fromtimestamp((START + 10 * INTERVAL) / 1000, tz=timezone.utc)
        dataset = fetcher(rows).fetch(
            "BTCUSDT", "5m", start_time_ms=START,
            end_time_ms=START + INTERVAL,
            now=now,
        )
        self.assertEqual(len(dataset.candles), 1)

    def test_max_candle_limit_is_enforced(self):
        now = datetime.fromtimestamp((START + 10 * INTERVAL) / 1000, tz=timezone.utc)
        with self.assertRaises(HistoricalDataError):
            fetcher(raw_rows(4)).fetch(
                "BTCUSDT", "5m", start_time_ms=START,
                end_time_ms=START + 10 * INTERVAL,
                max_candles=2, page_limit=2, now=now,
            )

    def test_bad_exchange_row_and_inconsistent_ohlc_are_rejected(self):
        rows = raw_rows(2)
        rows[0][2] = "98"
        now = datetime.fromtimestamp((START + 10 * INTERVAL) / 1000, tz=timezone.utc)
        with self.assertRaises(HistoricalDataError):
            fetcher(rows).fetch(
                "BTCUSDT", "5m", start_time_ms=START,
                end_time_ms=START + 10 * INTERVAL, now=now,
            )
        with self.assertRaises(HistoricalDataError):
            fetcher([["short"]]).fetch(
                "BTCUSDT", "5m", start_time_ms=START,
                end_time_ms=START + 10 * INTERVAL, now=now,
            )

    def test_invalid_range_and_future_end_are_rejected(self):
        now = datetime.fromtimestamp(START / 1000, tz=timezone.utc)
        source = fetcher(raw_rows(2))
        with self.assertRaises(HistoricalDataError):
            source.fetch(
                "BTCUSDT", "5m", start_time_ms=START + 1,
                end_time_ms=START, now=now,
            )
        with self.assertRaises(HistoricalDataError):
            source.fetch(
                "BTCUSDT", "5m", start_time_ms=START,
                end_time_ms=START + 100 * INTERVAL, now=now,
            )

    def test_end_to_end_public_ingestion_replay_and_validation_report(self):
        rows = raw_rows(65)
        client = FakeClient(rows)
        fetcher = HistoricalKlineFetcher(BinanceUsdMMarketData(client=client))

        def always_long(context, regime):
            return "LONG", Decimal("0.8"), ("TEST_RULE",)

        registry = StrategyRegistry([
            StrategyDefinition(
                "historical_job_test", "1", always_long,
                family="test", description="deterministic integration test",
            )
        ])
        replay = OHLCVReplayRunner(registry=registry)
        portfolio = PortfolioReplayRunner(registry=registry)
        job = HistoricalResearchJob(
            fetcher, replay_runner=replay, portfolio_runner=portfolio
        )
        now = datetime.fromtimestamp((START + 100 * INTERVAL) / 1000, tz=timezone.utc)
        report = job.run(
            ["BTCUSDT", "ETHUSDT"], "5m",
            start_time_ms=START,
            end_time_ms=START + 65 * INTERVAL - 1,
            page_limit=100,
            max_candles_per_symbol=100,
            now=now,
            include_portfolio=True,
            funding_events_by_symbol={
                "BTCUSDT": [{
                    "funding_time_ms": START + 60 * INTERVAL,
                    "funding_rate": Decimal("0.001"),
                    "mark_price": Decimal("100"),
                }],
                "ETHUSDT": [{
                    "funding_time_ms": START + 60 * INTERVAL,
                    "funding_rate": Decimal("0.001"),
                    "mark_price": Decimal("100"),
                }],
            },
        )
        self.assertEqual(len(report.datasets), 2)
        self.assertEqual(report.replay_report.combined_trade_count, 2)
        self.assertIsNotNone(report.portfolio_report)
        self.assertGreater(report.portfolio_report.trade_count, 0)
        self.assertEqual(report.portfolio_report.symbols, ("BTCUSDT", "ETHUSDT"))
        self.assertEqual(
            [result.funding_event_count for result in report.replay_report.replay_results],
            [1, 1],
        )
        self.assertTrue(all(
            trade.funding == trade.evidence.funding
            for result in report.replay_report.replay_results
            for trade in result.trades
        ))
        self.assertFalse(report.replay_report.portfolio_simulated)
        self.assertEqual(len(report.replay_report.validation_report.results), 2)
        self.assertEqual(
            {item.symbol for item in report.replay_report.validation_report.results},
            {"BTCUSDT", "ETHUSDT"},
        )
        artifact = json.loads(report.to_json())
        self.assertEqual(artifact["job_id"], report.job_id)
        self.assertEqual(len(artifact["datasets"]), 2)
        self.assertIn("fingerprint", artifact["datasets"][0])
        self.assertIn("actual_start_ms", artifact["datasets"][0])
        self.assertIn("actual_end_ms", artifact["datasets"][0])
        self.assertEqual(artifact["replay"]["combined_trade_count"], 2)
        self.assertIsNotNone(artifact["portfolio"])
        self.assertGreater(artifact["portfolio"]["trade_count"], 0)
        self.assertEqual(
            artifact["replay"]["symbols"][0]["funding_event_count"], 1
        )
        self.assertIn("funding", artifact["replay"]["symbols"][0]["trades"][0])
        self.assertTrue(client.calls)
        self.assertFalse(hasattr(client, "futures_create_order"))

    def test_research_job_fetches_and_records_funding_provenance_by_default(self):
        rows = raw_rows(65)
        client = FakeClient(rows)
        client.funding_rows = [{
            "symbol": "BTCUSDT",
            "fundingTime": START + 60 * INTERVAL,
            "fundingRate": "0.001",
            "markPrice": "100",
            "rateType": "Regular",
        }]
        job = HistoricalResearchJob(
            HistoricalKlineFetcher(BinanceUsdMMarketData(client=client))
        )
        now = datetime.fromtimestamp((START + 100 * INTERVAL) / 1000, tz=timezone.utc)
        report = job.run(
            ["BTCUSDT"], "5m",
            start_time_ms=START,
            end_time_ms=START + 65 * INTERVAL - 1,
            now=now,
        )
        self.assertEqual(len(report.funding_datasets), 1)
        self.assertEqual(len(report.funding_datasets[0].events), 1)
        self.assertEqual(report.replay_report.replay_results[0].funding_event_count, 1)
        artifact = json.loads(report.to_json())
        self.assertEqual(artifact["funding_datasets"][0]["event_count"], 1)
        self.assertEqual(
            artifact["funding_datasets"][0]["source"],
            "binance_usdm_public_futures_funding_rate",
        )
        self.assertTrue(client.funding_calls)

    def test_historical_research_job_rejects_duplicate_symbols(self):
        job = HistoricalResearchJob(
            HistoricalKlineFetcher(BinanceUsdMMarketData(client=FakeClient(raw_rows(65))))
        )
        now = datetime.fromtimestamp((START + 100 * INTERVAL) / 1000, tz=timezone.utc)
        with self.assertRaises(HistoricalDataError):
            job.run(
                ["BTCUSDT", "btcusdt"], "5m",
                start_time_ms=START, end_time_ms=START + 65 * INTERVAL - 1,
                now=now,
            )

    def test_funding_fetcher_paginates_and_fingerprints_events(self):
        client = FakeClient([])
        client.funding_rows = funding_rows(5)
        source = HistoricalFundingFetcher(BinanceUsdMMarketData(client=client))
        now = datetime.fromtimestamp((START + 10 * INTERVAL) / 1000, tz=timezone.utc)
        dataset = source.fetch(
            "BTCUSDT", start_time_ms=START,
            end_time_ms=START + 5 * INTERVAL,
            page_limit=2, max_events=10, now=now,
        )
        self.assertEqual(len(dataset.events), 5)
        self.assertEqual(len(client.funding_calls), 3)
        self.assertEqual(dataset.actual_start_ms, START)
        self.assertEqual(dataset.actual_end_ms, START + 4 * INTERVAL)
        self.assertEqual(dataset.source, "binance_usdm_public_futures_funding_rate")
        self.assertEqual(
            dataset.fingerprint,
            source.fetch(
                "BTCUSDT", start_time_ms=START,
                end_time_ms=START + 5 * INTERVAL,
                page_limit=2, max_events=10, now=now,
            ).fingerprint,
        )

    def test_funding_fetcher_rejects_duplicate_wrong_symbol_and_bad_rate(self):
        now = datetime.fromtimestamp((START + 10 * INTERVAL) / 1000, tz=timezone.utc)
        rows = funding_rows(3)
        rows[1] = dict(rows[0])
        client = FakeClient([])
        client.funding_rows = rows
        with self.assertRaises(HistoricalDataError):
            HistoricalFundingFetcher(BinanceUsdMMarketData(client=client)).fetch(
                "BTCUSDT", start_time_ms=START,
                end_time_ms=START + 10 * INTERVAL, now=now,
            )
        rows = funding_rows(1)
        rows[0]["symbol"] = "ETHUSDT"
        client.funding_rows = rows
        with self.assertRaises(HistoricalDataError):
            HistoricalFundingFetcher(BinanceUsdMMarketData(client=client)).fetch(
                "BTCUSDT", start_time_ms=START,
                end_time_ms=START + 10 * INTERVAL, now=now,
            )
        rows = funding_rows(1)
        rows[0]["fundingRate"] = "0.06"
        client.funding_rows = rows
        with self.assertRaises(HistoricalDataError):
            HistoricalFundingFetcher(BinanceUsdMMarketData(client=client)).fetch(
                "BTCUSDT", start_time_ms=START,
                end_time_ms=START + 10 * INTERVAL, now=now,
            )

    def test_funding_fetcher_allows_empty_history_and_rejects_future_end(self):
        client = FakeClient([])
        source = HistoricalFundingFetcher(BinanceUsdMMarketData(client=client))
        now = datetime.fromtimestamp((START + 10 * INTERVAL) / 1000, tz=timezone.utc)
        empty = source.fetch(
            "BTCUSDT", start_time_ms=START,
            end_time_ms=START + 10 * INTERVAL, now=now,
        )
        self.assertEqual(empty.events, ())
        self.assertIsNone(empty.actual_start_ms)
        with self.assertRaises(HistoricalDataError):
            source.fetch(
                "BTCUSDT", start_time_ms=START,
                end_time_ms=START + 100 * INTERVAL, now=now,
            )

    def test_dataset_candles_are_immutable(self):
        now = datetime.fromtimestamp((START + 10 * INTERVAL) / 1000, tz=timezone.utc)
        dataset = fetcher(raw_rows(2)).fetch(
            "BTCUSDT", "5m", start_time_ms=START,
            end_time_ms=START + 10 * INTERVAL, now=now,
        )
        with self.assertRaises(TypeError):
            dataset.candles[0]["close"] = 200


if __name__ == "__main__":
    unittest.main()
