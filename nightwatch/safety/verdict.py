from __future__ import annotations

from dataclasses import dataclass

LAYER_INPUT_RAIL = "input_rail"
LAYER_SIGNATURE = "signature"
LAYER_POLICY = "policy"
LAYER_JUDGE = "judge"
LAYER_MUTATION_GUARD = "mutation_guard"


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    layer: str = ""
    rule_id: str = ""
    reason: str = ""

    @classmethod
    def allow(cls, layer: str = "") -> "Verdict":
        return cls(True, layer)

    @classmethod
    def block(cls, layer: str, rule_id: str, reason: str = "") -> "Verdict":
        return cls(False, layer, rule_id, reason)
