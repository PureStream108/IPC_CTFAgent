"""Capability inheritance must never silently shadow another domain method."""

import inspect

import pytest

from backend.competition.service import CompetitionService
from backend.competition.store import CompetitionStore
from backend.core.orchestrator import Orchestrator
from backend.members.base_member import BaseMember


@pytest.mark.parametrize("entry_point", [
    CompetitionService, CompetitionStore, BaseMember, Orchestrator,
])
def test_each_operation_has_one_capability_owner(entry_point):
    owners = {}
    for capability in entry_point.__mro__[:-1]:
        if capability is not entry_point:
            assert "__init__" not in vars(capability), (
                "Resource and lock initialization belongs to the entry point"
            )
        for name, value in vars(capability).items():
            if not (
                inspect.isroutine(value)
                or isinstance(value, (staticmethod, classmethod, property))
            ):
                continue
            assert name not in owners, (
                f"{entry_point.__name__}.{name} is shadowed by capability inheritance: "
                f"{owners.get(name)} and {capability.__name__}"
            )
            owners[name] = capability.__name__
