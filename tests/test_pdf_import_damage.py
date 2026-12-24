"""L'import PDF ne doit plus abîmer les questions.

Toutes les questions de ce fichier sont inventées. Les PDF sont fabriqués par
les tests eux-mêmes ; aucune base n'est contactée.
"""

import json
import os
import sys
from unittest.mock import patch

import fitz
import pytest
from flask import Flask

sys.path.append(os.path.dirname(os.path.dirname(__file__)))

import db
import pdf_importer
import routes_pdf
from test_insert_questions import FakeConnection

A4 = (595, 842)


def make_pdf(path, pages, size=A4, logo=False):
    """Écrit un PDF. ``pages`` : une liste, par page, de (y, texte) ou (y, x, texte)."""
    doc = fitz.open()
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 40, 40), False)
    pix.clear_with(90)
    for lines in pages:
        page = doc.new_page(width=size[0], height=size[1])
        if logo:
            page.insert_image(fitz.Rect(500, 10, 540, 50), pixmap=pix)
        for line in lines:
            y, x, text = line if len(line) == 3 else (line[0], 56, line[1])
            page.insert_text((x, y), text, fontsize=10)
    doc.save(str(path))
    doc.close()
    return str(path)


def detect(text):
    return routes_pdf.detect_questions(text, module_id=1)


def values(question):
    return [a["value"] for a in question["answers"]]


def correct(question):
    return [a["value"] for a in question["answers"] if a["isok"]]


def reasons(data):
    return " | ".join(r for item in data["set_aside"] for r in item["reasons"])


# --------------------------------------------------------------- 1. marges


def straddling_pages():
    """Q1 finit en haut de la page 2, là où commence aussi Q2."""
    def furniture(n):
        return [(30, "Sample Garden Exam"), (825, f"Page {n} of 3")]

    return [
        furniture(1) + [
            (400, "NEW QUESTION 1"),
            (420, "Which tool digs a hole?"),
            (770, "A. Rake"),
            (785, "B. Spade"),
            (800, "C. Hose"),
        ],
        furniture(2) + [
            (45, "D. Glove"),
            (57, "Answer: B"),
            (69, "NEW QUESTION 2"),
            (81, "Which tool carries water?"),
            (200, "A. Bucket"),
            (215, "B. Fork"),
            (230, "C. String"),
            (245, "D. Label"),
            (260, "Answer: A"),
        ],
        furniture(3) + [
            (100, "NEW QUESTION 3"),
            (115, "Which plant is a tree?"),
            (130, "A. Oak"),
            (145, "B. Moss"),
            (160, "Answer: A"),
        ],
    ]


@pytest.mark.parametrize("visuals", [False, True])
def test_question_across_two_pages_keeps_its_own_choices(tmp_path, visuals):
    pdf = make_pdf(tmp_path / "x.pdf", straddling_pages())
    text = routes_pdf.extract_text_from_pdf(
        pdf, skip_first_page=False, detect_visuals=visuals
    )
    q1, q2, q3 = detect(text)["questions"]

    assert q1["text"] == "Which tool digs a hole?"
    assert values(q1) == ["Rake", "Spade", "Hose", "Glove"]
    assert correct(q1) == ["Spade"]
    assert q2["text"] == "Which tool carries water?"
    assert values(q2) == ["Bucket", "Fork", "String", "Label"]
    assert correct(q2) == ["Bucket"]
    assert values(q3) == ["Oak", "Moss"]


def test_repeated_headers_and_page_numbers_are_still_removed(tmp_path):
    pdf = make_pdf(tmp_path / "x.pdf", straddling_pages())
    text = routes_pdf.extract_text_from_pdf(pdf, skip_first_page=False)
    assert "NEW QUESTION 2" in text
    assert "Sample Garden Exam" not in text
    assert "Page " not in text


def test_bare_page_numbers_are_removed_but_a_number_ending_a_choice_is_kept(tmp_path):
    pages = []
    for n in range(1, 4):
        pages.append([
            (100, f"NEW QUESTION {n}"),
            (115, f"Which port does invented service {n} use?"),
            (770, "A. TCP port 80"),
            (785, "B. The alternative TCP port, which is"),
            (800, "8443" if n == 2 else "never open"),
            (828, 300, str(n)),
        ])
    pdf = make_pdf(tmp_path / "x.pdf", pages)
    text = routes_pdf.extract_text_from_pdf(pdf, skip_first_page=False)
    lines = text.splitlines()
    assert "8443" in lines
    assert not {"1", "2", "3"} & set(lines)


def test_tall_page_is_not_cut_at_a_fixed_height(tmp_path):
    pages = [[
        (1300, "NEW QUESTION 1"),
        (1320, "Which colour is warm?"),
        (1340, "A. Red"),
        (1360, "B. Blue"),
        (1380, "Answer: A"),
    ]]
    pdf = make_pdf(tmp_path / "x.pdf", pages, size=(842, 1684))
    text = routes_pdf.extract_text_from_pdf(pdf, skip_first_page=False)
    assert [values(q) for q in detect(text)["questions"]] == [["Red", "Blue"]]


def test_logo_repeated_on_every_page_does_not_enter_the_questions(tmp_path):
    pdf = make_pdf(tmp_path / "x.pdf", straddling_pages(), logo=True)
    with patch.object(routes_pdf, "_extract_visual_block", return_value="<img>") as visual:
        text = routes_pdf.extract_text_from_pdf(
            pdf, skip_first_page=False, detect_visuals=True
        )
    visual.assert_not_called()
    assert len(detect(text)["questions"]) == 3


def test_question_number_alone_at_the_top_is_not_a_page_number(tmp_path):
    pdf = make_pdf(tmp_path / "x.pdf", [[(40, "1."), (55, "Which is cold?")]])
    assert routes_pdf.extract_text_from_pdf(pdf, skip_first_page=False).startswith("1.")


# --------------------------------------- 2. « Reference » / « Explanation »


@pytest.mark.parametrize("choice", [
    "Reference architecture",
    "The Reference book",
    "Explanation of the rules",
    "Read the reference: chapter two",
])
def test_choice_containing_reference_or_explanation_is_kept(choice):
    text = routes_pdf._strip_explanation_sections(
        "NEW QUESTION 1\n"
        "What do you open first?\n"
        "A. A window\n"
        f"B. {choice}\n"
        "C. A door\n"
        "Answer: C\n"
        "NEW QUESTION 2\n"
        "Which is a fruit?\n"
        "A. Pear\n"
        "B. Brick\n"
        "Answer: A\n"
    )
    q1, q2 = detect(text)["questions"]
    assert values(q1) == ["A window", choice, "A door"]
    assert correct(q1) == ["A door"]
    assert values(q2) == ["Pear", "Brick"]


def test_choice_wrapped_on_a_line_starting_with_reference_is_kept():
    q, = detect(
        "NEW QUESTION 1\nWhat does the clerk consult?\n"
        "A. A map\nB. The large\nReference desk catalogue\nC. A clock\nAnswer: B\n"
    )["questions"]
    assert values(q) == ["A map", "The large Reference desk catalogue", "A clock"]
    assert correct(q) == ["The large Reference desk catalogue"]


def test_explanation_placed_before_the_answer_does_not_hide_the_answer():
    text = routes_pdf._strip_explanation_sections(
        "NEW QUESTION 1\nWhich is cold?\nA. Ice\nB. Fire\n"
        "Explanation:\nIce is frozen water.\nAnswer: A\n"
    )
    q, = detect(text)["questions"]
    assert values(q) == ["Ice", "Fire"]
    assert correct(q) == ["Ice"]


def test_real_explanation_section_is_still_removed():
    text = routes_pdf._strip_explanation_sections(
        "NEW QUESTION 1\nWhich is cold?\nA. Ice\nB. Fire\nAnswer: A\n"
        "Explanation/Reference:\nTwo remarks:\n1. Ice melts.\n2. Fire burns.\n"
        "NEW QUESTION 2\nWhich is loud?\nA. Drum\nB. Moss\nAnswer: A\n"
    )
    assert "melts" not in text
    q1, q2 = detect(text)["questions"]
    assert values(q1) == ["Ice", "Fire"]
    assert values(q2) == ["Drum", "Moss"]


# ------------------------------------------------------------ 3. « Answer: »


CHOICES = "NEW QUESTION 1\nPick the birds.\nA. Cat\nB. Robin\nC. Dog\nD. Heron"


@pytest.mark.parametrize("tail, expected", [
    (" Answer: BD\n", ["Robin", "Heron"]),
    ("Answer: B,D\n", ["Robin", "Heron"]),
    (" Correct Answer: B and D\n", ["Robin", "Heron"]),
    ("\nCorrect Answer: BD\n", ["Robin", "Heron"]),
    ("\nAnswer:\nB\n", ["Robin"]),
    ("\nAnswer: B. Because dogs and cats have no feathers\n", ["Robin"]),
    ("\nAnswer: B Explanation: dogs and cats have no feathers\n", ["Robin"]),
    ("\nAnswer: B\nDogs and cats have no feathers.\n", ["Robin"]),
])
def test_answer_is_read_and_leaves_the_last_choice(tail, expected):
    q, = detect(CHOICES + tail)["questions"]
    assert values(q) == ["Cat", "Robin", "Dog", "Heron"]
    assert correct(q) == expected


# ------------------------------------------------------- 4. choix numériques


def test_numeric_choices_survive_when_the_letter_is_in_its_own_column(tmp_path):
    lines = [(100, "NEW QUESTION 1"), (115, "How many legs has the invented stool?")]
    for i, number in enumerate(["3", "4", "5", "12"]):
        y = 130 + 15 * i
        # Le nombre est posé un rien plus haut que sa lettre, comme dans un tableau.
        lines += [(y, 56, "ABCD"[i] + "."), (y - 0.6, 160, number)]
    lines.append((200, "Answer: B"))
    pdf = make_pdf(tmp_path / "x.pdf", [lines])
    q, = detect(routes_pdf.extract_text_from_pdf(pdf, skip_first_page=False))["questions"]
    assert values(q) == ["3", "4", "5", "12"]
    assert correct(q) == ["4"]


def test_line_holding_only_a_number_is_not_deleted():
    assert routes_pdf._clean_extracted_text("A.\n4\nB.\n1/2") == "A.\n4\nB.\n1/2"


def test_address_at_line_start_does_not_split_the_question():
    q, = detect(
        "QUESTION 1\nWhich steps reach the invented host?\n1. Dial\n2. Wait\n"
        "A. Use the address\n10.0.0.1 directly\nB. Shout\nAnswer: A\n"
    )["questions"]
    assert q["text"] == "Which steps reach the invented host? 1. Dial 2. Wait"
    assert values(q) == ["Use the address 10.0.0.1 directly", "Shout"]


# ---------------------------------------------------- 5. JSON des réponses


def insert(questions):
    connection = FakeConnection()
    with patch("db.get_connection", return_value=connection):
        stats = db.insert_questions(1, {"questions": questions}, "no")
    return connection.cursor_obj, stats


def qcm(text, *choices, good=0, **extra):
    return {
        "text": text, "level": "medium", "nature": "qcm",
        "answers": [
            {"value": c, "target": None, "isok": int(i == good)}
            for i, c in enumerate(choices)
        ],
        **extra,
    }


def test_too_long_answer_never_reaches_the_database_as_broken_json():
    cursor, stats = insert([
        qcm("Long one?", "Short", "x" * 900),
        qcm("Normal one?", "Yes", "No"),
    ])
    for stored in cursor.answers:
        json.loads(stored)
    assert cursor.questions == {"Normal one?"}
    assert stats["imported_questions"] == 1
    assert [item["question"]["text"] for item in stats["set_aside"]] == ["Long one?"]
    assert "trop long" in stats["set_aside"][0]["reasons"][0]


def test_answer_that_just_fits_is_stored_whole():
    room = 700 - len(json.dumps({"target": None, "value": ""}))
    cursor, stats = insert([qcm("Edge?", "y" * room, "No")])
    assert stats["set_aside"] == []
    assert "y" * room in {json.loads(a)["value"] for a in cursor.answers}


def test_parser_does_not_shorten_a_long_choice_silently():
    data = detect(CHOICES + " " + "z" * 800 + "\nAnswer: B\n")
    assert data["questions"] == []
    assert "trop long" in reasons(data)


# ---------------------------------------------- 6. contrôle avant insertion


@pytest.mark.parametrize("text, reason", [
    ("NEW QUESTION 1\nOnly one?\nA. Alone\nAnswer: A\n", "nombre de choix"),
    ("NEW QUESTION 1\nSeven?\n" + "".join(f"{c}. v{c}\n" for c in "ABCDEFG") + "Answer: A\n",
     "nombre de choix"),
    ("NEW QUESTION 1\nNo choice here.\nAnswer: B\n", "nombre de choix"),
    ("NEW QUESTION 1\nNo answer?\nA. One\nB. Two\n", "aucune bonne réponse"),
    ("NEW QUESTION 1\nAnswer elsewhere?\nA. One\nB. Two\nAnswer: AD\n", "sans choix"),
    ("NEW QUESTION 1\nA hole?\nA. One\nB. Two\nD. Four\nAnswer: A\n", "suite des choix"),
    ("NEW QUESTION 1\nTwice?\nA. One\nB. Two\nA. Uno\nB. Due\nAnswer: A\n", "suite des choix"),
    ("NEW QUESTION 1\nA. One\nB. Two\nAnswer: A\n", "énoncé"),
    ("NEW QUESTION 1\nOrphan?\nAnswer: A\nA. One\nB. Two\n", "avant les choix"),
    ("NEW QUESTION 1\nMarker?\nA. One\nB. Two Answer: maybe the first\nAnswer: A\n", "Answer:"),
    ("NEW QUESTION 1\nLink?\nA. One\nB. Two https://dumps.invalid/q/12\nAnswer: A\n", "adresse web"),
])
def test_abnormal_question_is_set_aside_with_its_reason(text, reason):
    data = detect(text)
    assert data["questions"] == []
    assert len(data["set_aside"]) == 1
    assert reason in reasons(data)
    assert data["analysis"]["set_aside_questions"] == 1
    assert data["analysis"]["gap"] == 0


def test_question_without_title_after_an_answer_is_reported():
    data = detect(
        "NEW QUESTION 1\nWhich is cold?\nA. Ice\nB. Fire\nAnswer: A\n"
        "Which is loud?\nA. Drum\nB. Moss\nAnswer: A\n"
    )
    assert [values(q) for q in data["questions"]] == [["Ice", "Fire"]]
    assert "sans titre" in reasons(data)
    assert "Drum" in data["set_aside"][0]["question"]["text"]


def test_normal_questions_pass_the_control():
    data = detect(
        "NEW QUESTION 1\nWhich page of https://www.example.com is public?\n"
        "A. Home\nB. Admin\nAnswer: A\n"
        "NEW QUESTION 2\nThe invented lake is dry.\nAnswer: False\n"
        "NEW QUESTION 3\nHOTSPOT\nPlace the pins.\nAnswer:\n"
    )
    assert data["set_aside"] == []
    assert [q["nature"] for q in data["questions"]] == ["qcm", "truefalse", "matching"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    app = Flask(__name__)
    app.register_blueprint(pdf_importer.pdf_bp, url_prefix="/pdf")
    monkeypatch.setattr(pdf_importer, "UPLOAD_DIR", tmp_path)
    monkeypatch.setattr(pdf_importer, "PDF_SEARCH_ROOT", tmp_path)
    monkeypatch.setattr(pdf_importer, "db_conn", lambda: FakeConnection())
    monkeypatch.setattr(pdf_importer, "_is_file_imported", lambda name: False)
    monkeypatch.setattr(pdf_importer, "_record_file_imported", lambda name, module: None)
    return app.test_client()


MIXED = [[], [
    (100, "NEW QUESTION 1"), (115, "Which is cold?"),
    (130, "A. Ice"), (145, "B. Fire"), (160, "Answer: A"),
    (200, "NEW QUESTION 2"), (215, "Which is loud?"),
    (230, "A. Drum"), (245, "B. Moss"),
]]


def check_import(result, connection, tmp_path):
    assert result["status"] == "ok"
    assert connection.cursor_obj.questions == {"Which is cold?"}
    assert result["imported_questions"] == 1
    assert result["set_aside_questions"] == 1
    item, = result["set_aside"]
    assert item["text"] == "Which is loud?"
    assert "aucune bonne réponse" in item["reasons"][0]
    # La question entière reste disponible pour être corrigée.
    saved = json.loads((tmp_path / item["file"]).read_text(encoding="utf-8"))
    assert values(saved["set_aside"][0]["question"]) == ["Drum", "Moss"]


def test_import_from_the_page_reports_what_was_set_aside(client, tmp_path):
    pdf = make_pdf(tmp_path / "sample.pdf", MIXED)
    analysed = client.post(
        "/pdf/upload-pdf", data={"module_id": "1", "file_paths": json.dumps([pdf])}
    ).get_json()
    assert len(analysed["files"][0]["json_data"]["set_aside"]) == 1
    connection = FakeConnection()
    with patch("db.get_connection", return_value=connection):
        result = client.post(
            "/pdf/import-questions", data={"session_id": analysed["session_id"]}
        ).get_json()
    check_import(result, connection, tmp_path)


def test_local_import_reports_what_was_set_aside(client, tmp_path):
    make_pdf(tmp_path / "sample.pdf", MIXED)
    connection = FakeConnection()
    with patch("db.get_connection", return_value=connection):
        result = client.post(
            "/pdf/api/mcp/import-local", json={"module_id": 1, "file_paths": ["sample.pdf"]}
        ).get_json()
    check_import(result, connection, tmp_path)
    assert result["files"][0]["set_aside_questions"] == 1


def test_questions_already_in_a_session_are_checked_too(client, tmp_path):
    pdf_importer.SESSIONS["s1"] = {"domain_id": 1, "questions": [
        qcm("Which is cold?", "Ice", "Fire"),
        qcm("Which is loud?", "Drum", "Moss", good=None),
    ]}
    connection = FakeConnection()
    with patch("db.get_connection", return_value=connection):
        result = client.post("/pdf/import-questions", data={"session_id": "s1"}).get_json()
    check_import(result, connection, tmp_path)
