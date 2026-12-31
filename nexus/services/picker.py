"""按会话、发起人和卡片短码隔离的限时选择。"""

from __future__ import annotations

import re
import secrets
import time
from collections.abc import Sequence
from dataclasses import dataclass, field

from ..constants import PICK_SESSION_SECONDS

#: 打在 「Reply.notes」 上的标记：main.py 见到它就走「发送并记录消息 id」这条路，
#: 而不是普通的 「chain_result」 —— 因为普通发送拿不到消息 id，也就没法撤回。
PICK_NOTE = "pick"


@dataclass(frozen=True)
class PickOption:
    """候选列表里的一项。「index」 是展示给用户的序号，从 1 开始。"""

    index: int
    label: str
    url: str
    detail: str = ""
    group_id: int = 0
    tags: tuple[str, ...] = ()


@dataclass
class PickSession:
    """一次「等用户回数字」的会话。"""

    umo: str
    kind: str
    name: str
    options: tuple[PickOption, ...]
    subject_id: int = 0
    cover: str = ""
    sender: str = ""
    sub_id: int = 0
    original_url: str = ""
    code: str = field(default_factory=lambda: secrets.token_hex(2).upper())
    created_at: float = field(default_factory=time.time)
    message_ids: list[str] = field(default_factory=list)

    @property
    def expired(self) -> bool:
        return time.time() - self.created_at > PICK_SESSION_SECONDS

    def option(self, index: int) -> PickOption | None:
        for item in self.options:
            if item.index == index:
                return item
        return None


class PickRegistry:
    """每位成员可同时留多张卡。裸序号只用于没有歧义的选择。"""

    def __init__(self) -> None:
        self._sessions: dict[tuple[str, str, str], PickSession] = {}

    def open(
        self,
        umo: str,
        *,
        kind: str,
        name: str,
        options: Sequence[PickOption],
        subject_id: int = 0,
        cover: str = "",
        sender: str = "",
        sub_id: int = 0,
        original_url: str = "",
    ) -> PickSession:
        self._sweep()
        for key, old in list(self._sessions.items()):
            if key[:2] == (umo, sender) and (not sender or old.name == name):
                self._sessions.pop(key)
        session = PickSession(
            umo=umo,
            kind=kind,
            name=name,
            options=tuple(options),
            subject_id=subject_id,
            cover=cover,
            sender=sender,
            sub_id=sub_id,
            original_url=original_url,
        )
        self._sessions[umo, sender, session.code] = session
        return session

    def list_for(self, umo: str, sender: str = "") -> list[PickSession]:
        self._sweep()
        return [s for key, s in self._sessions.items() if key[:2] == (umo, sender)]

    def get(
        self, umo: str, sender: str = "", *, code: str = "", reply_to: str = ""
    ) -> PickSession | None:
        matches = self.list_for(umo, sender)
        if code:
            matches = [s for s in matches if s.code == code.upper()]
        if reply_to:
            matches = [s for s in matches if reply_to in s.message_ids]
        return matches[0] if len(matches) == 1 else None

    def note_message(self, umo: str, message_id: str, sender: str = "", code: str = "") -> None:
        session = self.get(umo, sender, code=code)
        if session is not None and message_id:
            session.message_ids.append(str(message_id))

    def resolve(
        self, umo: str, text: str, sender: str = "", reply_to: str = ""
    ) -> tuple[PickSession, PickOption] | None:
        token = str(text or "").strip().strip(".。、")
        found = re.fullmatch(r"(?:(?:/?选源\s+)?([0-9a-fA-F]{4})\s+)?([0-9]{1,3})", token)
        if not found:
            return None
        session = self.get(umo, sender, code=found[1] or "", reply_to=reply_to)
        if session is None:
            return None
        option = session.option(int(found[2]))
        return (session, option) if option is not None else None

    def drop(self, umo: str, sender: str = "", *, code: str = "") -> PickSession | None:
        session = self.get(umo, sender, code=code)
        if session is not None:
            self._sessions.pop((umo, sender, session.code), None)
        return session

    def stats(self) -> dict[str, int]:
        self._sweep()
        return {"pending": len(self._sessions)}

    def _sweep(self) -> None:
        for key, session in list(self._sessions.items()):
            if session.expired:
                self._sessions.pop(key, None)
