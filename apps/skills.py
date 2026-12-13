"""Procedural Skill Store (Step 5): reusable "how-to" routines.

Separated from memory (who the user is) — a skill is *how to do a recurring
task*, described as trigger phrases mapped to a list of tool steps. Seeded
skills cover the four foundation tools; user-taught routines are persisted in
the ``skills`` table and matched alongside the built-ins.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import ProceduralSkill

log = structlog.get_logger("apps.skills")


@dataclass(frozen=True)
class SkillDef:
    name: str
    description: str
    trigger_patterns: tuple[str, ...] = ()
    steps_or_tools: tuple[str, ...] = ()
    builtin: bool = field(default=True, kw_only=True)


DEFAULT_SKILLS: tuple[SkillDef, ...] = (
    SkillDef(
        name="daily_briefing",
        description="সকালের ব্রিফিং: সময় + আবহাওয়া",
        trigger_patterns=("সকাল", "ব্রিফিং", "briefing", "আজকের শুরু"),
        steps_or_tools=("get_current_time", "get_weather"),
    ),
    SkillDef(
        name="weather_report",
        description="কোনো জায়গার আবহাওয়া",
        trigger_patterns=("আবহাওয়া", "তাপমাত্রা", "weather", "আবহাওয়া কেমন"),
        steps_or_tools=("get_weather",),
    ),
    SkillDef(
        name="price_check",
        description="দাম/মূল্য যাচাই (ওয়েব থেকে)",
        trigger_patterns=("দাম", "মূল্য", "রেট", "price"),
        steps_or_tools=("web_search",),
    ),
    SkillDef(
        name="code_calculation",
        description="গণিত/হিসাব",
        trigger_patterns=(r"\d\s*[+\-*/x×]\s*\d", "গুণফল", "যোগফল", "হিসাব", "calculate"),
        steps_or_tools=("calculator",),
    ),
)


def _match_def(text: str, skill: SkillDef) -> bool:
    return any(re.search(pattern, text, re.I) for pattern in skill.trigger_patterns)


def match_default_skill(text: str) -> SkillDef | None:
    for skill in DEFAULT_SKILLS:
        if _match_def(text, skill):
            return skill
    return None


async def list_user_skills(session: AsyncSession, user_id: object) -> list[ProceduralSkill]:
    rows = (
        (
            await session.execute(
                select(ProceduralSkill)
                .where(ProceduralSkill.user_id == user_id)
                .order_by(ProceduralSkill.name)
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


def render_skills(user_skills: list[ProceduralSkill]) -> str:
    lines = [f"- {s.name}: {s.description or '—'}" for s in DEFAULT_SKILLS]
    lines += [f"- {s.name} (custom): {s.description or '—'}" for s in user_skills]
    return "সক্রিয় স্কিল:\n" + ("\n".join(lines) if lines else "- (কোনো স্কিল নেই)")
