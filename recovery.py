"""Standalone reference policy, adapted from Fadera's recovery architecture."""
from enum import Enum

class Outcome(Enum):
    VERIFIED = 'verified'
    REJECTED_BEFORE_WRITE = 'rejected_before_write'
    STALE_BEFORE_WRITE = 'stale_before_write'
    UNCERTAIN = 'uncertain'


def recovery(outcome: Outcome) -> str:
    return {Outcome.VERIFIED: 'continue',
            Outcome.REJECTED_BEFORE_WRITE: 'correct_and_replan',
            Outcome.STALE_BEFORE_WRITE: 'refresh_and_replan',
            Outcome.UNCERTAIN: 'inspect_without_replay'}[outcome]
