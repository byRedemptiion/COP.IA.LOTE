"""AnalysisService : capture + contexte + question → IA → résultat, entièrement journalisé."""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass

from alicia.core.actions.controller import ActionReply
from alicia.core.ai.base import (
    AnalysisRequest,
    AnalysisResult,
    DeltaCallback,
    PreparedAudio,
    VisionModel,
)
from alicia.core.ai.image_prep import prepare_image
from alicia.core.ai.prompts import (
    UNDERSTOOD_QUESTION,
    VOICE_QUESTION,
    TranscriptSplitter,
    build_system_prompt,
)
from alicia.core.capture.models import Frame, WindowInfo
from alicia.core.capture.service import CaptureService
from alicia.core.config import Settings
from alicia.core.errors import AliciaError, CaptureError, ProviderError, ProviderErrorKind
from alicia.core.logging_setup import operation
from alicia.core.persona import current as current_persona
from alicia.core.session.context import SessionContext
from alicia.games.profiles import GENERIC, GameProfile, resolve_profile

BRAIN_LABELS = {"rapide": "Cerveau rapide", "reflechi": "Cerveau réfléchi"}

log = logging.getLogger("alicia.analysis")


# Applis du quotidien : au premier plan, on n'est pas en train de jouer (le Copilote ne
# dépense pas d'appel à l'IA), même si un jeu a été vu il y a peu.
DESKTOP_APPS = {
    "discord.exe",
    "chrome.exe",
    "msedge.exe",
    "firefox.exe",
    "opera.exe",
    "opera_gx.exe",
    "brave.exe",
    "vivaldi.exe",
    "explorer.exe",
    "obs64.exe",
    "obs32.exe",
    "streamlabs obs.exe",
    "code.exe",
    "spotify.exe",
    "steam.exe",
    "steamwebhelper.exe",
    "epicgameslauncher.exe",
    "battle.net.exe",
    "ms-teams.exe",
    "teams.exe",
    "slack.exe",
    "whatsapp.exe",
    "telegram.exe",
    "notepad.exe",
    "notepad++.exe",
    "windowsterminal.exe",
    "cmd.exe",
    "powershell.exe",
    "python.exe",
    "pythonw.exe",
    "alicia-gui.exe",
    "alicia.exe",
    "claude.exe",
    "winword.exe",
    "excel.exe",
    "vlc.exe",
    "taskmgr.exe",
    "systemsettings.exe",
}


BLOCKED = ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION")


def finish_cut(text: str, finish_reason: str | None, quiet: bool = False) -> str:
    """Réponse arrêtée avant la fin : on le dit, au lieu d'un « vise un truc qui » muet.
    Limite de jetons : on s'arrête à la dernière phrase complète. Filtre de Google : on
    garde ce qui est venu et on le signale."""
    text = text.rstrip()
    if not text or finish_reason in (None, "STOP", "stop", "completed", "end_turn"):
        return text
    if finish_reason in ("MAX_TOKENS", "length", "max_output_tokens", "incomplete"):
        log.warning("Réponse coupée par la limite de jetons (%d caractères)", len(text))
        end = max(text.rfind(c) for c in ".!?…")
        if end > len(text) * 0.4:
            return text[: end + 1]
        return text + "…"
    if finish_reason in BLOCKED:
        log.warning("Réponse interrompue par le filtre de contenu (%s)", finish_reason)
        if quiet:  # duo : phrase propre, sans mention technique envoyée à l'autre robot
            end = max(text.rfind(c) for c in ".!?…")
            return text[: end + 1] if end > len(text) * 0.4 else text + "…"
        return text + " … (la suite a été bloquée par le filtre de Google)"
    return text


@dataclass
class AnalysisOutcome:
    operation_id: str
    frame: Frame | None
    result: AnalysisResult | None
    profile: str
    total_ms: int
    transcript: str | None = None  # question orale transcrite
    action: ActionReply | None = None  # demande d'action sur le PC (pas d'appel IA)


class AnalysisService:
    def __init__(
        self,
        settings: Settings,
        capture: CaptureService,
        model: VisionModel,
        session: SessionContext,
        transcriber=None,  # type: ignore[no-untyped-def]  # LocalTranscriber (voix → texte), facultatif
        router=None,  # type: ignore[no-untyped-def]  # texte → ActionReply | None (actions sur le PC)
    ) -> None:
        self.router = router
        self.transcriber = transcriber
        self.game_profile = settings.game_profile  # « auto » ou un profil choisi dans l'interface
        self.vision_mode = settings.capture.mode  # window | cursor | screen (modifiable en direct)
        self.timeline = None  # Timeline (mémoire de partie), branchée par l'interface
        self.settings = settings
        self.capture = capture
        self.model = model
        self.deep_model = None  # cerveau « réfléchi » (optionnel)
        self.stt = settings.voice.stt  # local (Whisper sur le PC) | gemini (Gemini transcrit)
        self.cloud_transcriber = None  # créé au premier besoin
        self.duo_peer = ""  # l'autre robot du duo quand il est actif (ALICIA chez VIIRUS…)
        # Dernier jeu vu au premier plan : sert quand tu poses la question depuis le bureau
        # ou depuis COP'IA'LOTE (la fenêtre du jeu n'est alors plus devant).
        self.last_game: tuple[GameProfile, WindowInfo, float] | None = None
        self.session = session
        self._topic_busy = threading.Lock()  # un seul résumé du sujet à la fois

    def analyze(
        self,
        window: WindowInfo | None,
        question: str,
        *,
        frame: Frame | None = None,
        on_frame=None,  # type: ignore[no-untyped-def]  # appelé dès que la capture est prête
        on_delta: DeltaCallback | None = None,
        on_transcript=None,  # type: ignore[no-untyped-def]  # question orale transcrite
        cancel: threading.Event | None = None,
        audio: PreparedAudio | None = None,
        web_search: bool = False,
        spoken: bool = False,
    ) -> AnalysisOutcome:
        with operation() as op_id:
            started = time.perf_counter()
            local_transcript = None
            dictated = False  # question dictée : l'IA dira d'abord ce qu'elle a compris
            transcriber = self._transcriber()
            if audio is not None and transcriber is not None:
                if hasattr(transcriber, "hint"):
                    transcriber.hint = (getattr(window, "title", "") or "")[:60]
                local_transcript = self._transcribe(transcriber, audio)
                if local_transcript:
                    from alicia.core.audio.wake import strip_wake_word

                    heard = local_transcript
                    local_transcript = strip_wake_word(local_transcript)
                    if not local_transcript:
                        raise AliciaError(
                            f"Oui ? Dis ta demande juste après « {current_persona().name} ».",
                            detail=f"seulement le mot de réveil : {heard!r}",
                        )
                if not local_transcript:
                    raise AliciaError(
                        "Je n'ai rien compris : parle un peu plus fort ou plus près du micro, "
                        "puis réessaie.",
                        detail="transcription vide",
                    )
                from alicia.core.ai.prompts import understood_locally

                understood = understood_locally(local_transcript)
                log.info("Entendu : %s", heard)
                log.info("Compris (local) : %s", understood)
                if on_transcript is not None:
                    on_transcript(understood)
                question, audio = understood, None
                dictated = True
            if audio is not None:
                question = VOICE_QUESTION
            else:
                question = question.strip() or "Que vois-tu d'important sur cet écran ?"
                if self.router is not None:
                    reply = self.router(question)
                    if reply is not None:
                        total = int((time.perf_counter() - started) * 1000)
                        log.info("Demande traitée comme action « %s » (sans IA)", reply.intent)
                        return AnalysisOutcome(
                            op_id,
                            None,
                            None,
                            "",
                            total,
                            question if dictated else local_transcript,
                            action=reply,
                        )
            vision = self.vision_mode
            if window is None and frame is None and vision == "window":
                vision = "screen"  # pas de jeu (bureau, réglages…) : l'écran entier
                log.info("Aucune application au premier plan : je regarde l'écran entier")
            mode = (
                f"question orale {audio.duration_s:.1f} s"
                if audio
                else (
                    "question orale transcrite localement"
                    if local_transcript
                    else "question écrite"
                )
            )
            log.info(
                "Analyse demandée (%s%s) — fenêtre « %s »",
                mode,
                ", recherche web autorisée" if web_search else "",
                window.title if window is not None else "—",
            )
            if audio is None:
                log.debug("Question : %s", question)
            if frame is None:
                try:
                    frame = self.capture.capture(window, vision, self.settings.capture.cursor_box)
                except CaptureError as exc:
                    if vision != "window":
                        raise
                    # Fenêtre réduite ou impossible à capturer : l'écran entier à la place.
                    log.warning(
                        "Capture de l'application impossible, écran entier : %s", exc.detail
                    )
                    frame = self.capture.capture(window, "screen", self.settings.capture.cursor_box)
            if on_frame is not None:
                on_frame(frame)
            if cancel is not None and cancel.is_set():
                raise ProviderError(ProviderErrorKind.CANCELLED, "Analyse annulée.")
            self._maybe_save(frame, op_id)

            from alicia.core.ai.factory import deep_reason

            # Avis, stats, stuff : du texte petit à l'écran → image plus nette
            sharp = audio is None and bool(deep_reason(question))
            image = prepare_image(
                frame.image,
                max(self.settings.capture.max_image_side, 1600)
                if sharp
                else self.settings.capture.max_image_side,
                self.settings.capture.jpeg_quality,
            )
            profile, game_note = self.game_for(frame.window)
            past_images, past_note = self._past_images(question if audio is None else "")
            # Cerveau rapide ou réfléchi : la personnalité (ALICIA / VIIRUS) reste la même.
            model, brain, reason = self.model, "rapide", ""
            if self.deep_model is not None and audio is None:
                from alicia.core.ai.factory import deep_reason

                found = deep_reason(question)
                if found:
                    model, brain, reason = self.deep_model, "reflechi", found
            found_pages: list = []  # type: ignore[type-arg]
            if web_search and model.provider == "ollama" and profile.sources and audio is None:
                # Ollama ne sait pas chercher : on cherche pour lui dans tes sites de référence
                from alicia.core.ai.local_search import search_sources

                found_pages = search_sources(question, profile.sources, profile.name)
            request = AnalysisRequest(
                question=question,
                images=(image, *past_images),
                system_prompt=build_system_prompt(
                    profile.prompt_context(web_search)
                    + game_note
                    + _pages_note(found_pages)
                    + (_guide_rules() if web_search else "")
                    + _duo_rules(self.duo_peer)
                    + self.notebook_note(window)
                    + vision_note(frame)
                    + past_note
                    + self.session.thread_note(only_side=True)  # duo, sujet en cours
                    + ("\n" + UNDERSTOOD_QUESTION if dictated else ""),
                    spoken=spoken,
                    brain=brain,
                ),
                history=self.session.history(),
                # La réflexion de Gemini compte dans ce budget : avec 1024, une réponse un peu
                # longue s'arrêtait en plein milieu (« vise un truc qui »).
                max_output_tokens=max(self.settings.ai.max_output_tokens, 2048),
                temperature=self.settings.ai.temperature,
                audio=audio,
                web_search=web_search,
            )
            log.info(
                "Jeu : %s (fenêtre %s, %s)%s",
                profile.name,
                frame.window.exe_name or "?",
                "choisi" if self.game_profile != "auto" else "détecté",
                f" — sources prioritaires : {', '.join(profile.sources)}"
                if web_search and profile.sources
                else "",
            )
            brain_label = BRAIN_LABELS[brain]
            log.info(
                "[%s] [%s] %s/%s%s",
                current_persona().title,
                brain_label,
                model.provider,
                model.model,
                f" — raison du routage : « {reason} »" if reason else "",
            )
            log.info(
                "Appel IA %s/%s — image %dx%d, %d Ko, profil %s, historique %d",
                model.provider,
                model.model,
                image.width,
                image.height,
                len(image.data) // 1024,
                profile.key,
                len(request.history),
            )
            splitter = None
            sink = on_delta
            if audio is not None or dictated:
                splitter = TranscriptSplitter(
                    on_transcript or (lambda _t: None), on_delta or (lambda _t: None)
                )
                sink = splitter.feed
            from alicia.core import usage

            usage.add("questions")
            try:
                result = model.analyze(request, on_delta=sink, cancel=cancel)
            except ProviderError as exc:
                level = logging.INFO if exc.kind is ProviderErrorKind.CANCELLED else logging.ERROR
                log.log(level, "Appel IA échoué [%s] : %s", exc.kind, exc.detail)
                raise
            transcript = None
            if splitter is not None:
                splitter.close()
                transcript = splitter.transcript
                from alicia.core.ai.prompts import split_transcript

                _, result.text = split_transcript(result.text)
                if dictated and transcript:
                    log.info("Compris (IA) : %s", transcript)
                else:
                    log.info("Question orale transcrite : %d caractères", len(transcript or ""))
                log.debug("Transcription : %s", transcript)
                if dictated:
                    question = transcript or question  # sinon la version comprise sur le PC
                else:
                    question = transcript or "(question orale inaudible)"
            relay = re.match(r"\s*\[TRANSMETTRE\]\s*(.+)", result.text, re.DOTALL)
            if relay and self.duo_peer:
                result.extra["duo_relay"] = relay.group(1).strip()
                log.info("[%s] demande de transmission au duo repérée par l'IA", brain_label)
            from alicia.core.guide import take_markers

            result.text, wants_page, wants_image = take_markers(result.text)
            if wants_page:
                result.extra["open_page"] = "1"
            if wants_image:
                result.extra["show_image"] = "1"
            if request.history and repeats(result.text, request.history):
                # Petit modèle qui recopie sa réponse précédente au lieu de répondre :
                # on relance une fois sans l'historique, en lui interdisant de la répéter.
                log.warning(
                    "[%s] [%s] réponse identique à une précédente (« %s ») : relance sans "
                    "l'historique",
                    current_persona().title,
                    brain_label,
                    result.text[:60],
                )
                from dataclasses import replace

                retry = replace(
                    request,
                    history=(),
                    system_prompt=request.system_prompt + NO_REPEAT.format(previous=result.text),
                )
                try:
                    again = model.analyze(retry, cancel=cancel)
                except ProviderError as exc:
                    log.warning("Relance impossible, réponse gardée : %s", exc.detail)
                else:
                    if splitter is not None:
                        from alicia.core.ai.prompts import split_transcript

                        _, again.text = split_transcript(again.text)
                    if again.text.strip() and not repeats(again.text, request.history):
                        again.first_token_ms = result.first_token_ms
                        result = again
                    else:
                        log.warning("Toujours la même réponse : le modèle est trop petit pour ça")
            if found_pages and not result.sources:
                from alicia.core.ai.base import Source

                result.sources = [Source(p.title, p.url) for p in found_pages]
            result.text = finish_cut(result.text, result.finish_reason)
            self.session.record(question, result.text)
            self.refresh_topic()
            if result.sources:
                log.info(
                    "Recherche web : %d source(s), requêtes %s",
                    len(result.sources),
                    result.search_queries,
                )
            if "search_disabled" in result.extra:
                log.warning("Réponse produite sans recherche web (refusée par le fournisseur)")
            total = int((time.perf_counter() - started) * 1000)
            result.extra["brain"] = brain_label
            log.info(
                "[%s] [%s] réponse en %d ms (%s/%s)",
                current_persona().title,
                brain_label,
                total,
                result.provider,
                result.model,
            )
            log.info(
                "Réponse IA : %d caractères, 1er mot %s ms, IA %d ms, total %d ms, jetons %s/%s, fin %s",
                len(result.text),
                result.first_token_ms,
                result.latency_ms,
                total,
                result.input_tokens,
                result.output_tokens,
                result.finish_reason,
            )
            log.debug("Réponse : %s", result.text)
            return AnalysisOutcome(
                op_id,
                frame,
                result,
                profile.key,
                total,
                transcript or (question if dictated else local_transcript),
            )

    def refresh_topic(self, wait: bool = False) -> None:
        """Le « sujet en cours » en une ligne, remis à jour en arrière-plan (petit appel rapide,
        sans image) : tous les modes le reçoivent pour garder le fil."""
        if self.model.provider == "fake" or not self.session.needs_topic():
            return  # démo : pas d'appel en plus
        if self._topic_busy.locked():
            return
        source = self.session.topic_source()
        if not source:
            return

        def work() -> None:
            with self._topic_busy:
                try:
                    from alicia.core import usage

                    usage.add("topic")
                    result = self.model.analyze(
                        AnalysisRequest(
                            question=(
                                "Voici le fil de la conversation :\n" + source + "\n\nEn UNE "
                                "ligne de 25 mots au plus, de quoi parle-t-on en ce moment ? "
                                "(jeu, sujet, ce qui est en cours ou réglé, ce qui a été promis "
                                "ou demandé). Écris seulement la ligne."
                            ),
                            images=(),
                            system_prompt=(
                                "Tu résumes une conversation entre un joueur et son robot "
                                "copilote, pour que le robot garde le fil. Factuel, au présent, "
                                "en français, une seule ligne, pas de guillemets."
                            ),
                            max_output_tokens=300,
                            temperature=0.2,
                            quick=True,
                        )
                    )
                    line = result.text.strip().splitlines()[0] if result.text.strip() else ""
                    self.session.set_topic(line)
                    if line:
                        log.info("Sujet en cours : %s", line)
                except Exception as exc:  # noqa: BLE001 — jamais bloquant
                    log.info("Sujet en cours non mis à jour : %r", exc)
                    self.session.set_topic("")

        if wait:
            work()
        else:
            threading.Thread(target=work, name="sujet", daemon=True).start()

    def debrief(self, minutes: int = 60, moments: tuple[str, ...] = ()) -> str:
        """Débrief de fin de partie : images de la mémoire de partie (jusqu'à 8) et
        interventions du Copilote, résumées par le cerveau réfléchi (ou rapide)."""
        from datetime import UTC, datetime, timedelta

        from PIL import Image

        from alicia.core.ai.prompts import build_system_prompt

        entries = []
        if self.timeline is not None:
            since = datetime.now(UTC) - timedelta(minutes=minutes)
            entries = [(when, path) for when, path in self.timeline.entries() if when >= since]
        if len(entries) > 8:  # 8 images réparties sur la partie
            step = (len(entries) - 1) / 7
            entries = [entries[round(i * step)] for i in range(8)]
        images, times = [], []
        for when, path in entries:
            try:
                with Image.open(path) as picture:
                    images.append(prepare_image(picture.convert("RGB"), 1024, 80))
                times.append(when.astimezone().strftime("%H:%M"))
            except OSError:
                continue
        if not images and not moments:
            raise AliciaError(
                "Rien à débriefer : active la mémoire de partie (Réglages → Perception), joue, "
                "puis redemande-moi le débrief.",
                detail="débrief sans images ni interventions",
            )
        key, name = self.game_key(None)
        notes = ""
        if moments:
            notes += "\nCe que tu as dit pendant la partie (Copilote) :\n" + "\n".join(
                f"- {m}" for m in moments[-10:]
            )
        if times:
            notes += f"\nImages jointes, dans l'ordre : {', '.join(times)}."
        model = self.deep_model or self.model
        rules = (
            "\nDÉBRIEF DE FIN DE PARTIE : le joueur te demande un bilan de sa partie"
            + (f" de {name}" if name else "")
            + ". À partir des images (moments de la partie) et de ce que tu as dit pendant, "
            "fais un débrief parlé, chaleureux et honnête : 1) ce qui s'est passé en deux "
            "phrases, 2) ce qui était bien, 3) les erreurs qui se répètent, 4) deux ou trois "
            "conseils concrets pour la prochaine fois. Pas de markdown, 150 mots maximum."
        )
        from alicia.core import usage

        usage.add("questions")
        result = model.analyze(
            AnalysisRequest(
                question="Fais-moi le débrief de ma partie.",
                images=tuple(images),
                system_prompt=build_system_prompt(
                    rules + notes + self.notebook_note(None), spoken=True, brain="reflechi"
                ),
                max_output_tokens=1200,
                temperature=0.5,
            )
        )
        log.info("Débrief : %d image(s), %d intervention(s)", len(images), len(moments))
        return result.text.strip()

    def game_key(self, window: WindowInfo | None = None) -> tuple[str, str]:
        """(clé, nom) du jeu en cours pour le carnet ; ("general", "") hors jeu."""
        profile, _note = self.game_for(window) if window is not None else (GENERIC, "")
        if window is None or profile is GENERIC:
            recent = self.last_game
            if recent is not None and time.monotonic() - recent[2] < GAME_MEMORY_S:
                profile, window = recent[0], recent[1]
        if profile is not GENERIC:
            return profile.key, profile.name
        if window is not None and window.exe_name:
            return "exe:" + window.exe_name.casefold(), window.title[:60] or window.exe_name
        return "general", ""

    def notebook_note(self, window: WindowInfo | None) -> str:
        from alicia.core.notebook import Notebook

        key, name = self.game_key(window)
        try:
            return Notebook().prompt_note(key, name or "ce jeu")
        except Exception:  # noqa: BLE001 - le carnet ne bloque jamais une réponse
            return ""

    def note_window(self, window: WindowInfo | None) -> None:
        """Retient le jeu au premier plan (appelé à chaque capture de la vision en direct)."""
        if window is None or not window.handle:
            return
        profile = resolve_profile(window, "auto")
        if profile is not GENERIC or window.fullscreen:
            previous = self.last_game
            self.last_game = (profile, window, time.monotonic())
            if previous is None or previous[1].exe_name != window.exe_name:
                log.info(
                    "Jeu au premier plan : %s (%s)",
                    profile.name if profile is not GENERIC else window.title,
                    window.exe_name or "?",
                )

    def cloud_stt(self) -> str | None:
        """Qui transcrit en ligne : "gemini" (IA Gemini), "openai" (IA ChatGPT), sinon None."""
        if self.stt != "gemini":  # réglage « en ligne » (nom historique)
            return None
        if self.model.provider == "gemini":
            return "gemini"
        if self.model.provider == "openai" and self.settings.ai.openai.api_key:
            return "openai"
        return None

    def local_stt(self) -> bool:
        """Transcrire la voix sur le PC (Whisper) ? Non si Gemini ou OpenAI transcrit."""
        return self.cloud_stt() is None

    def _transcriber(self):  # type: ignore[no-untyped-def]
        cloud = self.cloud_stt()
        if cloud is None:
            return self.transcriber
        if self.cloud_transcriber is None or getattr(self, "_cloud_kind", cloud) != cloud:
            from alicia.core.audio.stt import CloudTranscriber, OpenAITranscriber

            kind = CloudTranscriber if cloud == "gemini" else OpenAITranscriber
            self.cloud_transcriber = kind(self.settings.ai)
        self._cloud_kind = cloud
        return self.cloud_transcriber

    def _transcribe(self, transcriber, audio):  # type: ignore[no-untyped-def]
        """Transcrit ; si Gemini échoue (réseau, quota), Whisper sur le PC prend le relais."""
        if transcriber is not self.transcriber:
            from alicia.core import usage

            usage.add("stt")
        try:
            return transcriber.transcribe(audio)
        except ProviderError as exc:
            if transcriber is self.transcriber or self.transcriber is None:
                raise
            log.warning(
                "Transcription en ligne impossible (%s) : Whisper prend le relais", exc.detail
            )
            return self.transcriber.transcribe(audio)

    def playing(self, window: WindowInfo | None) -> bool:
        """Un jeu est-il en cours ? (jeu reconnu, appli plein écran, ou jeu vu il y a peu)"""
        if self.game_profile != "auto":
            return True
        if window is not None and (window.exe_name or "").casefold() in DESKTOP_APPS:
            return False  # Discord, navigateur, OBS… au premier plan : pas en jeu
        if window is not None and window.handle:
            if resolve_profile(window, "auto") is not GENERIC or window.fullscreen:
                return True
        recent = self.last_game
        return recent is not None and time.monotonic() - recent[2] < GAME_MEMORY_S

    def game_for(self, window: WindowInfo | None) -> tuple[GameProfile, str]:
        """Le jeu de la question, et une note pour l'IA quand il n'est pas dans la liste."""
        if self.game_profile != "auto":
            return resolve_profile(window, self.game_profile), ""
        profile = resolve_profile(window, "auto")
        has_app = window is not None and bool(window.handle) and bool(window.exe_name)
        if profile is not GENERIC:
            self.note_window(window)
            return profile, ""
        if has_app and window is not None and window.fullscreen:
            self.note_window(window)
            return profile, _app_note(window)
        recent = self.last_game
        if recent is not None and time.monotonic() - recent[2] < GAME_MEMORY_S:
            last_profile, last_window, seen = recent
            minutes = int((time.monotonic() - seen) // 60)
            log.info(
                "Jeu : %s (dernier jeu vu au premier plan, il y a %d min)",
                last_profile.name if last_profile is not GENERIC else last_window.title,
                minutes,
            )
            note = (
                "\nLe joueur pose sa question hors du jeu (bureau ou fenêtre de COP'IA'LOTE), "
                f"mais il jouait à ce jeu il y a {minutes or 'moins d’une'} minute(s)."
            )
            if last_profile is GENERIC:
                return last_profile, _app_note(last_window) + note
            return last_profile, note
        if has_app and window is not None:
            return profile, _app_note(window)
        return profile, (
            "\nAucun jeu n'est reconnu au premier plan. Si la question parle d'un jeu, déduis "
            "lequel de l'image ou de la question ; si ce n'est pas clair, demande-le."
        )

    def _past_images(self, question: str) -> tuple[tuple, str]:  # type: ignore[type-arg]
        """Question sur le passé (« il y a une heure ») : images de ce moment, si gardées."""
        if self.timeline is None or not question:
            return (), ""
        from datetime import datetime

        from PIL import Image

        from alicia.core.capture.timeline import find_past_moment

        when = find_past_moment(question)
        if when is None:
            return (), ""
        found = self.timeline.near(when, count=3)
        label = when.astimezone().strftime("%H:%M")
        if not found:
            log.info("Mémoire de partie : aucune image vers %s", label)
            return (), (
                f"\n\nLe joueur parle d'un moment passé (vers {label}), mais aucune capture de "
                "ce moment n'est gardée : dis-le simplement."
            )
        images, times = [], []
        for moment, path in found:
            try:
                with Image.open(path) as picture:
                    images.append(
                        prepare_image(
                            picture.convert("RGB"),
                            self.settings.capture.max_image_side,
                            self.settings.capture.jpeg_quality,
                        )
                    )
                times.append(moment.astimezone().strftime("%H:%M:%S"))
            except OSError as exc:
                log.warning("Mémoire de partie : image illisible %s (%r)", path.name, exc)
        if not images:
            return (), ""
        now = datetime.now().astimezone().strftime("%H:%M")
        log.info(
            "Mémoire de partie : %d image(s) vers %s jointes à la question", len(images), label
        )
        return tuple(images), (
            f"\n\nLa 1re image est l'écran actuel ({now}). Les suivantes viennent de la mémoire "
            f"de partie, prises à {', '.join(times)}, parce que le joueur parle de ce moment "
            "passé : appuie-toi sur elles pour répondre."
        )

    def _maybe_save(self, frame: Frame, op_id: str) -> None:
        if not self.settings.capture.save_captures:
            return
        folder = self.settings.captures_dir
        try:
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{frame.captured_at:%Y%m%d-%H%M%S}-{op_id}-{frame.backend}.png"
            frame.image.save(path)
            log.info("Capture enregistrée : %s", path)
        except OSError as exc:
            log.warning("Capture non enregistrée : %s", exc)


NO_REPEAT = (
    "\nATTENTION : ta réponse précédente était « {previous} ». Ne la répète surtout pas : "
    "réponds à la NOUVELLE question du joueur, avec d'autres mots.\n"
)


def _plain(text: str) -> str:
    import re

    return re.sub(r"[^\w]+", " ", text.casefold()).strip()


def repeats(answer: str, history) -> bool:  # type: ignore[no-untyped-def]
    """La réponse recopie-t-elle une réponse déjà donnée (« Non mais là… » en boucle) ?"""
    import difflib

    new = _plain(answer)
    if len(new) < 8:
        return False
    for turn in history:
        old = _plain(turn.answer)
        if old and (new == old or difflib.SequenceMatcher(None, new, old).ratio() >= 0.95):
            return True
    return False


GAME_MEMORY_S = 30 * 60  # le dernier jeu vu reste « le jeu en cours » pendant 30 min


def _app_note(window: WindowInfo) -> str:
    return (
        f"\nApplication du joueur au premier plan : « {window.title} » ({window.exe_name}). "
        "Ce jeu n'a pas de profil dans COP'IA'LOTE : déduis-le du titre et de l'image, "
        "et dis-le si tu n'es pas sûr."
    )


def _duo_rules(peer: str) -> str:
    if not peer:
        return ""
    return (
        f"\nDuo : tu peux faire passer un message à {peer} (l'autre robot, chez le pote du "
        "joueur), qui le dira à voix haute. Si le joueur te demande de transmettre, dire, "
        f"demander ou faire passer quelque chose à {peer} ou à son joueur (même « ce que je "
        "viens de te dire »), réponds UNIQUEMENT : [TRANSMETTRE] suivi de sa demande, "
        "complétée avec ce qu'il t'a dit avant si besoin. Sinon, n'en parle pas.\n"
    )


def _guide_rules() -> str:
    from alicia.core.guide import GUIDE_RULES

    return GUIDE_RULES


def _pages_note(pages: list) -> str:  # type: ignore[type-arg]
    if not pages:
        return ""
    from alicia.core.ai.local_search import pages_context

    return pages_context(pages)


def vision_note(frame: Frame) -> str:
    """Précise à l'IA ce qu'elle regarde (écran entier, zone du curseur)."""
    if frame.mode == "cursor":
        return (
            "\n\nL'image est une zone autour du curseur de la souris du joueur. Le cercle rose "
            "marque le curseur : c'est ce qu'il te montre (objet, sort, bouton, texte) ; "
            "réponds d'abord à propos de cet élément."
        )
    if frame.mode == "screen":
        note = "\n\nL'image montre l'écran entier du joueur, pas seulement le jeu."
        if frame.cursor is not None:
            note += " Le cercle rose marque son curseur de souris."
        return note
    return ""
