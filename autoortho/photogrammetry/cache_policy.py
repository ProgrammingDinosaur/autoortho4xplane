"""Cross-flight policy by source. No settings or network imports.

The application owner authorized persistence of converted models on
2026-12-27. Live use still requires current metadata and attribution. No
provider payloads, background downloads or disconnected service. A user pin
only affects LRU. The seven-day ceiling is an application choice.
"""
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Policy:
    provider: str
    dataset: str
    generation: int
    lifetime: int
    protect: bool = False
    offline: bool = False
    prefetch: bool = False

    @property
    def enabled(self):
        return self.lifetime > 0

    def accepts(self, created, expires, now):
        return self.enabled and created <= now < expires <= created + self.lifetime


SESSION = Policy("", "", 0, 0)
EARTH = Policy("google-earth", "rocktree", 1, 7 * 86400, protect=True)
LAB = Policy("photo-lab", "generated-city", 1, 30 * 86400, protect=True, offline=True)


def policies():
    # Keep a disabled source here with lifetime zero so stopped maintenance
    # can retire its existing models even when no worker may start.
    return EARTH, LAB


def policy_for(provider, dataset):
    for policy in policies():
        if (policy.provider, policy.dataset) == (provider, dataset):
            return policy
    return SESSION
