import json

from app.pipeline import evaluation, generation
from tests.gen_helpers import NOTE_TYPES, raw, spec
from tests.pdf_factory import PageSpec, build, to_bytes


def fake_call(request):
    """single → 2 cards; facts → 1 fact; cards → 1 card."""
    props = request.output_schema["properties"]
    if "facts" in props:
        return raw({"facts": [{"fact": "Wave-off when fouled", "kind": "rule", "importance": 5,
                               "source_excerpt": "Carrier landings demand precise airspeed control"}]})
    if "fact" in props["cards"]["items"]["anyOf"][0]["properties"]:
        return raw({"Basic": [{"Front": "Second-pass question?", "Back": "x", "fact": 1}], "Cloze": []})
    return raw({"Basic": [{"Front": f"One-pass question {i}?", "Back": "x", "importance": 4,
                           "source_excerpt": "Carrier landings demand precise airspeed control"} for i in range(2)],
                "Cloze": []})


def test_run_review_and_score(tmp_path):
    page = PageSpec()
    for i in range(6):
        page.heading(f"{i + 1}. Part {i}", 16).paragraph(6, tag=f"E{i}")
    pdf_path = tmp_path / "doc.pdf"
    pdf_path.write_bytes(to_bytes(build([page, PageSpec().paragraph(10)])))

    out = tmp_path / "runs" / "r1"
    html_page = evaluation.run(
        [pdf_path], spec=spec(), note_types=NOTE_TYPES, strategies=["single", "two_pass"], chunks_per_doc=2,
        target_tokens=200, call=fake_call, params=generation.GenParams("m", 32768, 4096, 8192), out_dir=out,
        log=lambda m: None,
    )
    record = json.loads((out / "run.json").read_text())
    key = json.loads((out / "key.json").read_text())
    assert len(record["chunks"]) == 2
    assert all(set(v.values()) == {"single", "two_pass"} for v in key.values())

    # The page is blind: no strategy name in what it shows.
    data = json.dumps(evaluation.review_data(record, key))
    assert "single" not in data and "two_pass" not in data and "facts" not in data
    text = html_page.read_text()
    assert "Jeu" in text and "localStorage" in text

    # Rate: keep every card of the one-pass strategy, reject the others; prefer one-pass.
    ratings, prefs = {}, {}
    for entry in record["chunks"]:
        for label, strategy in key[entry["id"]].items():
            for j, _ in enumerate(entry["results"][strategy]["cards"]):
                ratings[f"{entry['id']}:{label}:{j}"] = "keep" if strategy == "single" else "reject"
            if strategy == "single":
                prefs[entry["id"]] = label
    notes = tmp_path / "notes.json"
    notes.write_text(json.dumps({"run_id": "r1", "ratings": ratings, "prefs": prefs, "notes": {}}))

    stats = evaluation.score(out, notes)
    assert stats["single"]["keep_per_chunk"] == 2.0 and stats["single"]["preferred"] == 2
    assert stats["two_pass"]["rated"] == {"reject": 2} and stats["two_pass"]["keep_per_chunk"] == 0
    assert stats["single"]["share"]["keep"] == 1.0


def test_pick_chunks_spreads_over_the_document():
    chunks = [evaluation.pdf.Chunk(i, i, i, "", "x" * 2000) for i in range(10)]
    ex = evaluation.pdf.Extraction("t", 10, [], chunks)
    assert [c.idx for c in evaluation.pick_chunks(ex, 4)] == [1, 3, 6, 8]
    assert len(evaluation.pick_chunks(ex, 20)) == 10


def test_baseline_compares_stored_cards_with_the_current_prompt(tmp_path):
    base = {
        "run_id": "old", "prompt_version": "old-version", "strategies": ["single", "two_pass"],
        "chunks": [
            {"id": "c0", "document": "d.pdf", "title": "T", "pages": [1, 1], "heading_path": "H", "text": "x " * 300,
             "results": {"single": {"cards": []}, "two_pass": {"cards": []}}},  # empty everywhere: skipped
            {"id": "c1", "document": "d.pdf", "title": "T", "pages": [2, 3], "heading_path": "H2",
             "text": "Carrier landings demand precise airspeed control. " * 20,
             "results": {"single": {"cards": []},
                         "two_pass": {"cards": [{"note_type": "Basic", "fields": {"Front": "In X, old question?",
                                                                                  "Back": "a"},
                                                 "importance": 4, "source_excerpt": "", "excerpt_found": False}]}}},
        ],
    }
    out = tmp_path / "new"
    evaluation.run([], spec=spec(), note_types=NOTE_TYPES, strategies=["two_pass"], chunks_per_doc=4,
                   target_tokens=1500, call=fake_call, params=generation.GenParams("m", 32768, 4096, 8192),
                   out_dir=out, log=lambda m: None, baseline=(base, "two_pass"))
    record = json.loads((out / "run.json").read_text())
    assert record["strategies"] == ["two_pass@old-version", f"two_pass@{generation.PROMPT_VERSION}"]
    assert len(record["chunks"]) == 1 and record["chunks"][0]["pages"] == [2, 3]
    results = record["chunks"][0]["results"]
    assert results["two_pass@old-version"]["cards"][0]["fields"]["Front"] == "In X, old question?"
    assert results[f"two_pass@{generation.PROMPT_VERSION}"]["cards"][0]["fields"]["Front"] == "Second-pass question?"
    data = json.dumps(evaluation.review_data(record, json.loads((out / "key.json").read_text())))
    assert "old-version" not in data and generation.PROMPT_VERSION not in data  # still blind


def test_form_metrics():
    cards = [
        {"fields": {"Front": "In the 1st Squadron, what is X?", "Back": "x"}},
        {"fields": {"Front": "Which calls are used? (2)", "Back": "- Joker\n- Bingo"}},
        {"fields": {"Front": "What is X, and how does it differ from Y?", "Back": ""}},
        {"fields": {"Text": "The {{c1::LSO}} grades passes.", "Back Extra": ""}},
    ]
    m = evaluation.form_metrics(cards)
    assert m == {"preamble": 0.25, "multi_question": 0.33, "empty_answer": 0.33, "answer_chars": 5,
                 "list_answers": 0.33, "count_hint": 0.33}


def test_score_leaves_out_unreviewed_chunks(tmp_path):
    record = {"strategies": ["a", "b"], "chunks": [
        {"id": f"c{i}", "results": {s: {"cards": [{"fields": {"Front": "q?", "Back": "x"}, "excerpt_found": True}]}
                                    for s in ("a", "b")}} for i in range(3)]}
    (tmp_path / "run.json").write_text(json.dumps(record))
    (tmp_path / "key.json").write_text(json.dumps({f"c{i}": {"A": "a", "B": "b"} for i in range(3)}))
    notes = tmp_path / "n.json"
    notes.write_text(json.dumps({"ratings": {"c0:A:0": "keep", "c0:B:0": "reject"}, "prefs": {"c0": "A"}}))
    stats = evaluation.score(tmp_path, notes)
    assert stats["a"]["chunks"] == 1 and stats["a"]["keep_per_chunk"] == 1.0 and stats["b"]["cards"] == 1
