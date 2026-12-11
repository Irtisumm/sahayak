"""Telegram adapter (Roadmap Phase 1+).

Implements ``ChannelAdapter`` using the Telegram Bot API. Verifies the
``X-Telegram-Bot-Api-Secret-Token`` header and maps ``callback_query`` updates to
approval decisions (PROJECT_PLAN.md 4.4.1).
"""
