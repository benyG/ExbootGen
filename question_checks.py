"""Contrôle des questions avant leur insertion en base.

Une question douteuse n'est ni corrigée ni supprimée : elle est mise de côté,
avec les raisons, pour qu'une personne la relise.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable

# Taille de la colonne ``answers.text``, qui contient le JSON d'une réponse.
ANSWER_JSON_MAX = 700

QCM_MIN_CHOICES = 2
QCM_MAX_CHOICES = 6
_CHOICE_NATURES = {"qcm", "truefalse"}

_ANSWER_MARKER_RE = re.compile(r"\bAnswers?\s*:", re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_URL_RE = re.compile(r"(?:\bhttps?://|\bwww\.)([^\s/:<>\"')\]]+)", re.I)
# Adresses d'illustration, normales dans un énoncé.
_SAMPLE_HOST_RE = re.compile(
    r"(?:^|\.)(?:example|contoso|fabrikam)(?:\.\w+)+$"
    r"|(?:^|\.)(?:localhost|example|test)$"
    r"|^\d{1,3}(?:\.\d{1,3}){3}$",
    re.I,
)


def answer_value(answer: dict) -> str:
    return str(answer.get("value") or answer.get("text") or "").strip()


def encode_answer(answer: dict) -> str:
    """JSON stocké dans ``answers.text`` : tout sauf ``isok``, jamais coupé."""
    data = {k: v for k, v in answer.items() if k not in ("isok", "value", "text")}
    data["value"] = answer_value(answer)
    return json.dumps(data, ensure_ascii=False)


class AnswerTooLongError(ValueError):
    """Un choix ne tient pas dans ``answers.text`` : rien n'a été écrit."""


def oversized_reasons(encoded_answers: Iterable[str | None]) -> list[str]:
    """
    Signale les JSON trop longs pour la colonne, avec le rang du choix.
    ``None`` tient la place d'un choix vide, qui n'est pas enregistré.
    """
    return [
        f"choix {position} trop long"
        f" ({len(encoded)} caractères une fois enregistré, maximum {ANSWER_JSON_MAX})"
        for position, encoded in enumerate(encoded_answers, start=1)
        if encoded is not None and len(encoded) > ANSWER_JSON_MAX
    ]


def oversized_message(reasons: list[str]) -> str:
    """Message pour la personne qui enregistre une question."""
    text = " ; ".join(reasons)
    return f"{text[0].upper()}{text[1:]}. Rien n'a été enregistré : raccourcissez puis réessayez."


def find_oversized_answers(question: dict) -> list[str]:
    """Signale les choix d'une question dont le JSON ne tient pas dans la colonne."""
    return oversized_reasons(
        encode_answer(answer) if answer_value(answer) else None
        for answer in question.get("answers") or []
    )


def _is_correct(answer: dict) -> bool:
    try:
        return int(answer.get("isok") or 0) == 1
    except (TypeError, ValueError):
        return False


def _has_source_url(text: str) -> bool:
    hosts = (h.rstrip(".,;?!") for h in _URL_RE.findall(_TAG_RE.sub(" ", text)))
    return any("." in host and not _SAMPLE_HOST_RE.search(host) for host in hosts)


def find_question_issues(question: dict) -> list[str]:
    """Raisons de mettre la question de côté ; liste vide si elle est normale."""
    reasons = []
    answers = [a for a in question.get("answers") or [] if answer_value(a)]
    nature = str(question.get("nature") or "qcm").strip().lower()

    if not str(question.get("text") or "").strip():
        reasons.append("énoncé absent")

    if nature in _CHOICE_NATURES:
        count = len(answers)
        if nature == "truefalse":
            normal, expected = count == 2, "2"
        else:
            normal = QCM_MIN_CHOICES <= count <= QCM_MAX_CHOICES
            expected = f"de {QCM_MIN_CHOICES} à {QCM_MAX_CHOICES}"
        if not normal:
            reasons.append(f"nombre de choix anormal : {count} (attendu : {expected})")
        if not any(_is_correct(a) for a in answers):
            reasons.append("aucune bonne réponse indiquée")

    texts = [str(question.get("context") or ""), str(question.get("text") or "")]
    texts += [answer_value(a) for a in answers]
    if any(_ANSWER_MARKER_RE.search(t) for t in texts):
        reasons.append("le texte contient « Answer: »")
    if any(_has_source_url(t) for t in texts):
        reasons.append("le texte contient une adresse web, sans doute celle de la source")

    return reasons + find_oversized_answers(question)


def split_questions(questions: list[dict]) -> tuple[list[dict], list[dict[str, Any]]]:
    """Sépare les questions normales de celles à mettre de côté."""
    accepted, set_aside = [], []
    for question in questions:
        reasons = find_question_issues(question)
        if reasons:
            set_aside.append({"question": question, "reasons": reasons})
        else:
            accepted.append(question)
    return accepted, set_aside
