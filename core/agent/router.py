"""Message router (Roadmap Phase 2+).

Classifies each message into ``chat | task | command | teach | approval``
(PROJECT_PLAN.md 4.4.3). Commands and teach-steps are rule-based; the rest use a
fast classifier model with a confidence floor below which we ask for clarity.
"""
