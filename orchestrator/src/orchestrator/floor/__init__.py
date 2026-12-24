"""FloorPolicy seam (M2.6): who speaks next.

See types.py for the pure control-flow types (ConversationView, FloorDecision variants,
the FloorPolicy Protocol), round_robin.py / raise_hand.py for the two M2.6 policies, and
scorer.py for the hand-raise-collection seam (HandRaiseScorer Protocol +
AnthropicHandRaiseScorer + FakeHandRaiseScorer).
"""
from .raise_hand import RaiseHandFloorPolicy, StopRulesConfig
from .pipeline import PipelineFloorPolicy, changed_nothing, evidence_ok, parse_verdict, recorded_exit
from .round_robin import RoundRobinFloorPolicy, next_seat
from .scorer import (
    AnthropicHandRaiseScorer,
    FakeHandRaiseScorer,
    HandRaiseScorer,
    PersonaBrief,
    ScorerError,
)
from .types import AskHuman, ConversationView, Converged, Done, FloorDecision, FloorPolicy, Grant, Parallel

__all__ = [
    "ConversationView", "Grant", "Parallel", "Converged", "AskHuman", "Done",
    "PipelineFloorPolicy", "parse_verdict", "evidence_ok", "changed_nothing", "recorded_exit", "FloorDecision", "FloorPolicy",
    "RoundRobinFloorPolicy", "next_seat",
    "RaiseHandFloorPolicy", "StopRulesConfig",
    "HandRaiseScorer", "AnthropicHandRaiseScorer", "FakeHandRaiseScorer", "PersonaBrief", "ScorerError",
]
