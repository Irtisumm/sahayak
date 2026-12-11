"""Inbox journal (Roadmap Phase 1+).

Writes every incoming event idempotently (unique ``(channel, channel_message_id)``)
and enqueues it. See PROJECT_PLAN.md 4.4.2.
"""
