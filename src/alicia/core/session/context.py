"""Contexte de session : UN seul fil de conversation, partagé par tous les modes.

Avant, chaque mode avait sa vision : tes questions gardaient 3 échanges (vite chassés par les
remarques du Copilote et les réponses au chat), le Copilote, le chat du live et le duo ne
savaient rien de la discussion. Maintenant :
- tes échanges avec ton robot (6 derniers, 15 min) sont gardés à part : les remarques ne les
  chassent plus ;
- ses remarques à lui (Copilote), le chat du live et le duo ont leur propre place ;
- tout est horodaté, avec qui parle, et chaque mode reçoit le fil avant de répondre ;
- le « sujet en cours » tient en une ligne, remise à jour de temps en temps (voir
  ``needs_topic`` / ``set_topic``), et rappelé à tous les modes.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass

from alicia.core.ai.base import Turn, ago

PLAYER_KEEP = 6  # échanges avec ton joueur
ASIDE_KEEP = 6  # remarques spontanées, chat, duo
WINDOW_S = 15 * 60  # au-delà, c'est une autre conversation
ALWAYS_KEEP = 2  # les 2 derniers échanges avec le joueur restent même après 15 min
TOPIC_EVERY = 2  # sujet remis à jour tous les 2 échanges avec le joueur…
TOPIC_STALE_S = 5 * 60  # … ou au premier échange après 5 min


@dataclass(frozen=True)
class Entry:
    kind: str  # player, copilot, chat, duo
    turn: Turn  # question/réponse envoyées au modèle (réponse vide : pas d'échange)
    note: str  # la ligne courte du fil

    @property
    def at(self) -> float:
        return self.turn.at


def _short(text: str, size: int = 160) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= size else text[: size - 1].rstrip() + "…"


class SessionContext:
    def __init__(self, history_turns: int = 3) -> None:
        self._lock = threading.Lock()
        self._history_turns = history_turns
        self._turns: deque[Entry] = deque(maxlen=max(history_turns, PLAYER_KEEP))
        self._asides: deque[Entry] = deque(maxlen=ASIDE_KEEP)
        self.facts: dict[str, str] = {}  # infos données par le joueur (V0.5)
        self.topic = ""
        self.topic_at = 0.0
        self._since_topic = 0

    # --- enregistrer -----------------------------------------------------------------------

    def record(
        self, question: str, answer: str, kind: str = "player", note: str = "", at: float = 0.0
    ) -> None:
        at = at or time.time()
        if not note:
            note = (
                f"Ton joueur : « {_short(question)} » → toi : « {_short(answer)} »"
                if kind == "player"
                else f"Toi, de toi-même : « {_short(answer)} »"
            )
        entry = Entry(kind, Turn(question, answer, at), note)
        with self._lock:
            if kind == "player":
                self._turns.append(entry)
                self._since_topic += 1
            else:
                self._asides.append(entry)

    def note_said(self, kind: str, note: str) -> None:
        """Une phrase du fil sans échange question/réponse (ex. l'autre robot qui parle)."""
        self.record("", "", kind, note)

    # --- relire ----------------------------------------------------------------------------

    def _recent(self, now: float) -> list[Entry]:
        with self._lock:
            players = list(self._turns)
            asides = list(self._asides)
        keep = [e for i, e in enumerate(players) if now - e.at < WINDOW_S or i >= len(players) - 2]
        keep += [e for e in asides if now - e.at < WINDOW_S]
        return sorted(keep, key=lambda e: e.at)

    def history(self, now: float | None = None) -> tuple[Turn, ...]:
        """Les échanges envoyés au modèle comme conversation (dans l'ordre)."""
        if self._history_turns == 0:
            return ()
        now = time.time() if now is None else now
        return tuple(e.turn for e in self._recent(now) if e.turn.question and e.turn.answer)

    def thread_note(self, now: float | None = None, only_side: bool = False, limit: int = 8) -> str:
        """Le fil de la conversation, tous modes confondus, pour un mode qui ne reçoit pas
        l'historique (Copilote, chat du live, duo). ``only_side`` : seulement ce qui n'est pas
        déjà dans ``history()`` (ex. ce que l'autre robot a dit)."""
        now = time.time() if now is None else now
        entries = self._recent(now)
        if only_side:
            entries = [e for e in entries if not (e.turn.question and e.turn.answer)]
        rows = [f"- [{ago(e.at, now)}] {e.note}" for e in entries[-limit:]]
        text = ""
        if rows:
            text += (
                "\nFIL DE LA CONVERSATION (tous modes confondus, du plus ancien au plus "
                "récent ; ce qui est passé est terminé, mais c'est ce dont vous parliez : "
                "garde le fil, ne te contredis pas, ne répète pas ce que tu viens de dire) :\n"
                + "\n".join(rows)
                + "\n"
            )
        return text + self.topic_note(now)

    def topic_note(self, now: float | None = None) -> str:
        now = time.time() if now is None else now
        if not self.topic or now - self.topic_at > 2 * WINDOW_S:
            return ""
        return f"SUJET EN COURS ({ago(self.topic_at, now)}) : {self.topic}\n"

    # --- sujet en cours --------------------------------------------------------------------

    def needs_topic(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self._lock:
            fresh = self._since_topic
        if fresh == 0:
            return False
        return fresh >= TOPIC_EVERY or not self.topic or now - self.topic_at > TOPIC_STALE_S

    def topic_source(self, now: float | None = None) -> str:
        """Le fil, pour demander à l'IA le sujet en une ligne."""
        now = time.time() if now is None else now
        return "\n".join(f"[{ago(e.at, now)}] {e.note}" for e in self._recent(now)[-10:])

    def set_topic(self, text: str, now: float | None = None) -> None:
        text = _short(text.strip().strip("«»\"' ").removeprefix("Sujet :").strip(), 200)
        with self._lock:
            self._since_topic = 0
            if text:
                self.topic = text
                self.topic_at = time.time() if now is None else now

    # --- oublier ---------------------------------------------------------------------------

    def clear_turns(self) -> None:
        """Oublie la conversation (pas les infos du joueur) : nouvelle personnalité."""
        with self._lock:
            self._turns.clear()
            self._asides.clear()
            self.topic, self.topic_at, self._since_topic = "", 0.0, 0

    def clear(self) -> None:
        self.clear_turns()
        with self._lock:
            self.facts.clear()

    @property
    def last(self) -> Turn | None:
        with self._lock:
            return self._turns[-1].turn if self._turns else None
