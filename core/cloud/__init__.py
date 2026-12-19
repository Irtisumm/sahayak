"""Optional cloud-backed artifact storage.

This package is intentionally empty of eager imports: importing ``core.cloud``
must never load an optional cloud SDK, read environment configuration, or open
a network connection. Feature-disabled operation therefore has no side effects.
"""
