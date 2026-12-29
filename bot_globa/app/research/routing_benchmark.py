"""Run locally with python -m app.research.routing_benchmark. No model or database."""

from __future__ import annotations

import csv
from dataclasses import asdict, dataclass
from pathlib import Path

from app.bot.personal_oracle_handlers import choose_route, needs_route_clarification
from app.research.personal_oracle_routing_eval import ROUTING_CASES, RoutingCase

BENCHMARK = Path(__file__).with_name("routing_v2.tsv")


def routing_cases_v2() -> tuple[RoutingCase, ...]:
    """Preserve the original 36 verbatim, including their disputed labels."""
    with BENCHMARK.open(encoding="utf-8", newline="") as stream:
        rows = csv.DictReader(stream, delimiter="\t")
        extra = tuple(
            RoutingCase(
                row["case_id"],
                row["question"],
                row["persona"],
                row["topic"] or None,
                {"0": False, "1": True}[row["clarify"]],
            )
            for row in rows
        )
    return (*ROUTING_CASES, *extra)


@dataclass(frozen=True)
class RoutingScore:
    total: int
    persona: int
    topic: int
    labelled_topics: int
    clarification: int
    exact: int
    first_action: int
    prompts: int
    mismatches: tuple[str, ...]


def score(cases: tuple[RoutingCase, ...]) -> RoutingScore:
    """Score the next action separately from the router's internal default.

    A clarification interrupts the initial choice. Distinguish the scope picker
    from the personal/work clarification. A direct action scores its practice.
    This metric does not judge answer quality or actual button delivery.
    """
    personas = topics = labelled = clarifications = actions = prompts = 0
    failures = []
    for case in cases:
        choice = choose_route(case.question)
        ask = needs_route_clarification(case.question)
        persona_ok = choice.flow.persona_code == case.expected_persona
        topic_ok = case.expected_topic is None or choice.topic == case.expected_topic
        ask_ok = ask == case.expected_clarification
        personas += persona_ok
        labelled += case.expected_topic is not None
        topics += topic_ok and case.expected_topic is not None
        clarifications += ask_ok
        prompts += ask
        if not (persona_ok and topic_ok and ask_ok):
            failures.append(case.case_id)
        if ask_ok:
            if ask:
                actions += (choice.flow.persona_code == "astrologer") == (
                    case.expected_persona == "astrologer"
                )
            else:
                actions += persona_ok

    return RoutingScore(
        len(cases),
        personas,
        topics,
        labelled,
        clarifications,
        len(cases) - len(failures),
        actions,
        prompts,
        tuple(failures),
    )


if __name__ == "__main__":
    cases = routing_cases_v2()
    for label, sample in (
        ("v1", ROUTING_CASES),
        ("dev", tuple(c for c in cases if c.case_id.startswith("dev-"))),
        ("check", tuple(c for c in cases if c.case_id.startswith("check-"))),
        ("v2", cases),
    ):
        print(label, asdict(score(sample)))
