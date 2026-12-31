"""写入前的作品确认，避免系列名把 TV、宣传片和新季度绑在一起。"""

from __future__ import annotations

import re

from ..models import Subject
from ..render import build_picker_card
from ..titles import normalize, season_number, similarity
from .base import Deps, Reply, make_card, style_for
from .picker import PICK_NOTE, PickOption
from .search import RESOLVE_CANDIDATES, pick_by_season


def precise_match(sid: int, title: str, other_id: int, other_title: str) -> bool:
    if sid and other_id:
        return sid == other_id
    return (
        bool(normalize(title))
        and normalize(title) == normalize(other_title)
        and (season_number(title) or 1) == (season_number(other_title) or 1)
    )


def promo(subject: Subject) -> bool:
    return bool(
        re.search(
            r"(?<![A-Za-z])(?:CM|PV|MAD)(?![A-Za-z])|宣传片|预告片",
            " ".join((subject.platform, subject.name, subject.name_cn)),
            re.I,
        )
    )


async def choose_subject(
    deps: Deps, umo: str, sender: str, query: str, kind: str
) -> tuple[str, Reply | None]:
    """返回确定的编号或只读候选；数字直接查询，不二次按名字解析。"""
    if query.isdecimal():
        return query, None
    found = await deps.hub.bangumi.search(query, limit=RESOLVE_CANDIDATES)
    chosen = pick_by_season(query, found)
    if not chosen:
        return query, None
    wanted = season_number(query)
    exact = [
        s for s in found if any(precise_match(0, query, 0, n) for n in (s.display_name, s.name))
    ]
    if len(exact) == 1 and (not promo(exact[0]) or "cm" in query.lower() or "pv" in query.lower()):
        return str(exact[0].id), None

    def score(s: Subject) -> float:
        return max(similarity(query, n) for n in (s.display_name, s.name))

    near = [s for s in found if score(s) >= max(0.5, score(chosen) - 0.08)]
    season_hit = not wanted or wanted in (
        season_number(chosen.display_name),
        season_number(chosen.name),
    )
    if len(near) < 2 and season_hit and not promo(chosen) and score(chosen) >= 0.7:
        return str(chosen.id), None
    options = []
    for i, s in enumerate(found, 1):
        details = " · ".join(
            filter(
                None,
                (
                    s.platform or s.type_label,
                    s.air_date[:4],
                    f"共 {s.total_episodes} 集" if s.total_episodes else "",
                    f"Bangumi {s.id}",
                ),
            )
        )
        options.append(PickOption(i, s.display_name, str(s.id), detail=details))
    session = deps.picker.open(umo, kind=kind, name=query, options=options, sender=sender)
    hint = f"请在 3 分钟内回复序号，或发送 {session.code} 1。未选前不会修改清单。"
    title = "确认要订阅的条目" if kind == "subject_sub" else "确认要追的条目"
    plain = "\n".join([title, *(f"{o.index}. {o.label} · {o.detail}" for o in options), hint])
    theme, _ = await style_for(deps, umo)
    html = build_picker_card(
        theme,
        title=title,
        subtitle=query,
        options=[(str(o.index), o.label, o.detail, "") for o in options],
        hint=hint,
        width=deps.conf.card_width,
        subjects=True,
    )
    return "", Reply(
        text=plain,
        card=make_card(html, plain=plain, title=title, theme=theme, width=deps.conf.card_width),
        notes=(PICK_NOTE, session.code),
    )
