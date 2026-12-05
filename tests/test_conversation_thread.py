from alicia.core.ai.base import AnalysisResult
from alicia.core.session.context import SessionContext


def test_remarks_no_longer_push_the_talk_out():
    session = SessionContext(3)
    session.record("on fait quoi contre Hogger ?", "Tank-le près du pont.", at=1000)
    for i in range(6):  # le Copilote et le chat parlent beaucoup
        session.record("(Copilote)", f"Remarque {i}", "copilot", at=1010 + i)
    turns = session.history(now=1100)
    assert turns[0].question == "on fait quoi contre Hogger ?"  # toujours là
    assert [t.at for t in turns] == sorted(t.at for t in turns)


def test_every_mode_gets_the_same_thread():
    session = SessionContext(3)
    session.record("c'est quoi ce boss ?", "Hogger, le chef gnoll.", at=1000)
    session.record("(Copilote)", "Attention, il enrage !", "copilot", at=1030)
    session.note_said("duo", "ALICIA (l'autre robot, pas ton joueur) : « Nova est mort »")
    note = session.thread_note(now=1060)
    assert "Hogger" in note and "il enrage" in note and "Nova est mort" in note
    assert "FIL DE LA CONVERSATION" in note
    side = session.thread_note(now=1060, only_side=True)  # déjà dans l'historique : pas répété
    assert "Hogger" not in side and "Nova est mort" in side
    assert all(t.answer for t in session.history(now=1060))  # pas d'échange vide envoyé


def test_old_talk_drops_after_15_min_but_last_two_stay():
    session = SessionContext(3)
    for i in range(4):
        session.record(f"q{i}", f"r{i}", at=1000 + i)
    session.record("(Copilote)", "vieux", "copilot", at=1000)
    turns = session.history(now=1000 + 20 * 60)
    assert [t.question for t in turns] == ["q2", "q3"]


class TopicModel:
    provider, model = "test", "test-1"

    def __init__(self):
        self.requests = []

    def analyze(self, request, on_delta=None, cancel=None):
        self.requests.append(request)
        return AnalysisResult("On prépare le combat contre Hogger.\nblabla", "test", "test-1", 1)


def test_topic_line_is_refreshed_and_shared(tmp_path, monkeypatch):
    from alicia.core.analysis.service import AnalysisService
    from alicia.core.config import load_settings

    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    model = TopicModel()
    session = SessionContext(3)
    service = AnalysisService(
        load_settings(environ={"ALICE_AI_PROVIDER": "fake"}), None, model, session
    )
    session.record("c'est quoi ce boss ?", "Hogger.")
    assert session.needs_topic()
    service.refresh_topic(wait=True)
    assert session.topic == "On prépare le combat contre Hogger."
    assert not session.needs_topic() and not model.requests[0].images
    assert "SUJET EN COURS" in session.thread_note() and "Hogger" in session.thread_note()
    session.clear_turns()  # nouvelle personnalité : on repart de zéro
    assert not session.topic and session.thread_note() == ""
