"""Le JSON d'une réponse n'est jamais coupé, quelle que soit la façon de l'écrire.

Questions inventées ; la base est simulée.
"""

import json
import os
import sys
from unittest.mock import patch

import pytest
from flask import Flask

sys.path.append(os.path.dirname(os.path.dirname(__file__)))

import app as app_module
import db
import edit_questions
import quest

LONG = "z" * 750


class RecordingConnection:
    """Accepte toutes les requêtes et retient les écritures."""

    def __init__(self):
        self.writes = []
        self.lastrowid = 0

    def cursor(self, **_kwargs):
        return self

    def execute(self, query, params=()):
        if not query.strip().upper().startswith("SELECT"):
            self.writes.append((" ".join(query.split()), params))
            self.lastrowid += 1

    def fetchone(self):
        return (1, 1)

    def fetchall(self):
        return []

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass

    def answers(self):
        return [json.loads(p[0]) for q, p in self.writes if q.startswith("INSERT INTO answers")]


@pytest.fixture
def connection():
    return RecordingConnection()


@pytest.fixture
def client(connection, monkeypatch):
    monkeypatch.setattr(quest.mysql.connector, "connect", lambda **_kwargs: connection)
    app = Flask(__name__)
    app.register_blueprint(quest.quest_bp, url_prefix="/quest")
    app.register_blueprint(edit_questions.edit_question_bp, url_prefix="/edit-question")
    return app.test_client()


def send_quest(client, answers):
    question = {"text": "Which is cold?", "answers": answers}
    return client.post("/quest/api/questions", json={"module_id": 1, "question": question})


def send_create(client, answers):
    return client.post(
        "/edit-question/api/questions",
        json={"module_id": 1, "text": "Which is cold?", "answers": answers},
    )


def send_update(client, answers):
    return client.put(
        "/edit-question/api/questions/5", json={"text": "Which is cold?", "answers": answers}
    )


SENDERS = pytest.mark.parametrize("send", [send_quest, send_create, send_update])


@SENDERS
def test_too_long_choice_is_named_and_nothing_is_written(client, connection, send):
    # Le choix vide compte dans la numérotation : c'est celle que voit la personne.
    response = send(client, [{"value": "Ice", "isok": 1}, {"value": ""}, {"value": LONG}])
    assert response.status_code == 400
    error = response.get_json()["error"]
    assert "Choix 3 trop long" in error
    assert "Rien n'a été enregistré" in error
    assert connection.writes == []


@SENDERS
def test_choice_that_just_fits_is_stored_whole(client, connection, send):
    longest = "y" * (700 - len(json.dumps({"value": ""})))
    response = send(client, [{"value": "Ice", "isok": 1}, {"value": longest}])
    assert response.status_code in (200, 201)
    assert connection.answers() == [{"value": "Ice"}, {"value": longest}]


def test_editor_counts_the_extra_fields_of_an_answer(client, connection):
    response = send_update(client, [{"value": "Ice", "isok": 1, "meta": {"target": LONG}}])
    assert response.status_code == 400
    assert connection.writes == []


def test_add_answers_signals_a_too_long_choice_and_writes_nothing(connection):
    with patch("db.get_connection", return_value=connection):
        with pytest.raises(ValueError, match="choix 2 trop long"):
            db.add_answers(5, [{"value": "Ice", "isok": 1}, {"value": "Fire", "target": LONG}])
    assert connection.writes == []


def test_add_answers_keeps_the_stored_format(connection):
    with patch("db.get_connection", return_value=connection):
        db.add_answers(5, [{"value": "Ice", "target": "Cold", "isok": 1}])
    assert connection.writes[0][1] == ('{"value": "Ice", "target": "Cold"}',)


class FixContext:
    def __init__(self):
        self.lines, self.counters = [], {}

    def log(self, line):
        self.lines.append(line)

    def update_counters(self, **values):
        self.counters.update(values)

    def wait_if_paused(self):
        pass


@pytest.mark.parametrize("action", ["drag", "matching"])
def test_fix_job_reports_the_question_and_carries_on(connection, action):
    questions = [{"id": 1, "text": "Sort."}, {"id": 2, "text": "Match."}]
    replies = {1: LONG, 2: "Short"}

    def fake_ai(_provider, _cert, batch, _mode):
        qid = batch[0]["id"]
        return [{"question_id": qid, "answers": [{"value": replies[qid], "isok": 1}]}]

    context = FixContext()
    with patch.object(app_module, "correct_questions", fake_ai), \
         patch.object(app_module, "API_REQUEST_DELAY", 0), \
         patch.object(app_module, "_compute_fix_progress",
                      return_value={"total": 2, "corrected": 0, "remaining": 2}), \
         patch("app.db.get_providers", return_value=[(1, "Vendor")]), \
         patch("app.db.get_certifications_by_provider", return_value=[(1, "Exam")]), \
         patch("app.db.get_questions_without_answers_by_nature", return_value=questions), \
         patch("db.get_connection", return_value=connection):
        app_module.run_fix(context, 1, 1, action)

    line, = [l for l in context.lines if "trop long" in l]
    assert "Question 1" in line and "à la main" in line
    assert "base de données" not in line
    assert connection.answers() == [{"value": "Short"}]
    assert (context.counters["processed"], context.counters["corrected"]) == (2, 1)
