"""Elite Trader v10 core package.

The v10 implementation is developed alongside, not in place of, the v9.1 baseline.
"""
from .accounting import AccountingLedger, LedgerIntegrityError, LedgerValidationError
from .risk import OpenPositionRisk, RiskConfig, RiskDecision, RiskGovernor, RiskStatus
from .execution import BookLevel, ExecutionConfig, FillSlice, OrderBookSnapshot, PaperExecutionSimulator, PaperFill, SymbolTradingRules
from .paper_engine import PaperEngineResult, PaperTradingEngine, calculate_funding_cash_flow
from .market_data import BinanceUsdMMarketData, MarketDataHealth
from .scanner import PaperMarketScanner, ScanCycle, ScanCycleError, SymbolScan
from .intelligence import MarketContext, MarketContextBuilder, RegimeAssessment, RegimeEngine

__all__ = [
    "AccountingLedger", "LedgerIntegrityError", "LedgerValidationError",
    "OpenPositionRisk", "RiskConfig", "RiskDecision", "RiskGovernor", "RiskStatus",
    "BookLevel", "ExecutionConfig", "FillSlice", "OrderBookSnapshot",
    "PaperExecutionSimulator", "PaperFill", "SymbolTradingRules",
    "PaperEngineResult", "PaperTradingEngine", "calculate_funding_cash_flow",
    "BinanceUsdMMarketData", "MarketDataHealth",
    "PaperMarketScanner", "ScanCycle", "ScanCycleError", "SymbolScan",
    "MarketContext", "MarketContextBuilder", "RegimeAssessment", "RegimeEngine",
]

from .strategies import (StrategyDefinition, StrategyEvaluation, StrategyEvaluator, StrategyRegistry, StrategyHypothesis, StrategyDiscoveryQueue, INITIAL_STRATEGY_IDS, STRATEGY_IDS)
__all__ += ["StrategyDefinition", "StrategyEvaluation", "StrategyEvaluator", "StrategyRegistry", "StrategyHypothesis", "StrategyDiscoveryQueue", "INITIAL_STRATEGY_IDS", "STRATEGY_IDS"]

from .candidates import CandidateBatch, CandidateRanker, CandidateRecord
__all__ += ["CandidateBatch", "CandidateRanker", "CandidateRecord"]

from .journal import DecisionJournal, DecisionJournalError, JournalAppend, JournalEvent, JournalIntegrityError, JournalConflictError, JournalValidationError
__all__ += ["DecisionJournal", "DecisionJournalError", "JournalAppend", "JournalEvent", "JournalIntegrityError", "JournalConflictError", "JournalValidationError"]

from .pipeline import DecisionPipeline, DecisionPipelineError, DecisionPipelineJournalError, DecisionPipelineResult
__all__ += ["DecisionPipeline", "DecisionPipelineError", "DecisionPipelineJournalError", "DecisionPipelineResult"]

from .handoff import PaperCandidateExecutor, PaperCandidateHandoffResult, PaperHandoffError, PaperHandoffJournalError
__all__ += ["PaperCandidateExecutor", "PaperCandidateHandoffResult", "PaperHandoffError", "PaperHandoffJournalError"]

from .performance import PerformanceIntegrityError, StrategyPerformanceAnalyzer, StrategyPerformanceGroup, StrategyPerformanceReport, StrategyTradeEvidence
__all__ += ["PerformanceIntegrityError", "StrategyPerformanceAnalyzer", "StrategyPerformanceGroup", "StrategyPerformanceReport", "StrategyTradeEvidence"]

from .validation import (StrategyValidationReport, StrategyValidationResult, ValidationInputError, WalkForwardFold, WalkForwardValidator)
__all__ += ["StrategyValidationReport", "StrategyValidationResult", "ValidationInputError", "WalkForwardFold", "WalkForwardValidator"]

from .research import ParameterSearchPlan, ParameterSearchPlanner, ParameterTrial, ResearchDataWindow, ResearchPlanError
__all__ += ["ParameterSearchPlan", "ParameterSearchPlanner", "ParameterTrial", "ResearchDataWindow", "ResearchPlanError"]
from .lifecycle import StrategyLifecycleError, StrategyLifecycleManager, StrategyLifecycleRecord
__all__ += ["StrategyLifecycleError", "StrategyLifecycleManager", "StrategyLifecycleRecord"]

from .operator_dashboard import (DashboardCandidate, DashboardEvent, DashboardHealth, DashboardMarket, DashboardPosition, DashboardStrategy, OperatorDashboardBuilder, OperatorDashboardSnapshot)
__all__ += ["DashboardCandidate", "DashboardEvent", "DashboardHealth", "DashboardMarket", "DashboardPosition", "DashboardStrategy", "OperatorDashboardBuilder", "OperatorDashboardSnapshot"]

from .replay import (OHLCVReplayRunner, ReplayInputError, ReplayResult, ReplayTrade, ReplayResearchRunner, ReplayResearchReport)
__all__ += ["OHLCVReplayRunner", "ReplayInputError", "ReplayResult", "ReplayTrade", "ReplayResearchRunner", "ReplayResearchReport"]

from .historical_data import (HistoricalDataError, HistoricalKlineDataset, HistoricalKlineFetcher, HistoricalFundingDataset, HistoricalFundingFetcher, HistoricalResearchJob, HistoricalResearchReport)
__all__ += ["HistoricalDataError", "HistoricalKlineDataset", "HistoricalKlineFetcher", "HistoricalFundingDataset", "HistoricalFundingFetcher", "HistoricalResearchJob", "HistoricalResearchReport"]

from .portfolio_replay import PortfolioReplayResult, PortfolioReplayRunner
__all__ += ["PortfolioReplayResult", "PortfolioReplayRunner"]

from .operator_api import DASHBOARD_API_SCHEMA_VERSION, DashboardSerializationError, snapshot_to_dict, snapshot_to_json
__all__ += ["DASHBOARD_API_SCHEMA_VERSION", "DashboardSerializationError", "snapshot_to_dict", "snapshot_to_json"]

from .operator_http import OperatorHttpServer, OperatorHttpServerError
__all__ += ["OperatorHttpServer", "OperatorHttpServerError"]
