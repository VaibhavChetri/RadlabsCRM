"""Import of a daily call sheet: one firm per row, with a phone cell and a note.
Two header styles are in use: Name / Website / Phone number / Note and
Company name / Number / Website / My notes."""

import json
from io import BytesIO

from openpyxl import Workbook

from models import Lead, LeadNote

STYLE_A = ["Name", "Website", "Phone number", "Note"]
STYLE_B = ["Company name", "Number", "Website", "My notes"]


def _xlsx(*rows) -> bytes:
    book = Workbook()
    for row in rows:
        book.active.append(row)
    out = BytesIO()
    book.save(out)
    return out.getvalue()


def _upload(client, headers, content: bytes) -> tuple[dict, dict]:
    """Upload as the screen does: preview, then import with the suggested mapping."""
    file = {"file": ("calls.xlsx", content)}
    preview = client.post("/imports/preview", files=file, headers=headers)
    assert preview.status_code == 200, preview.text
    res = client.post("/imports", files=file, headers=headers, data={
        "mapping": json.dumps(preview.json()["mapping"]), "source": "Cold list"})
    assert res.status_code == 200, res.text
    return preview.json(), res.json()


def _notes(db) -> dict:
    """{company: [note, ...]} oldest first."""
    db.expire_all()
    found = {lead.company: [] for lead in db.query(Lead)}
    for note, company in (db.query(LeadNote, Lead.company)
                          .join(Lead, Lead.id == LeadNote.lead_id).order_by(LeadNote.id)):
        found[company].append(note.body)
    return found


def test_both_call_sheet_styles_import_firms_with_their_notes(client, auth_headers, db):
    headers = auth_headers(name="Asha")

    preview, report = _upload(client, headers, _xlsx(
        STYLE_A, ["Acme & Co.", "acme.in", "+91 90000 00001", "Asked to send details."]))
    assert preview["preset"] == "Call sheet"
    assert preview["mapping"] == {"Name": "company", "Website": "website",
                                  "Phone number": "phone", "Note": "notes"}
    assert (report["added"], report["skipped"]) == (1, 0)

    preview, report = _upload(client, headers, _xlsx(
        STYLE_B, ["Globex LLP", "+91 90000 00002", "globex.in", "No answer."]))
    assert preview["mapping"] == {"Company name": "company", "Number": "phone",
                                  "Website": "website", "My notes": "notes"}
    assert (report["added"], report["skipped"]) == (1, 0)
    assert report["rows"][0]["name"] == "Globex LLP"

    acme = db.query(Lead).filter(Lead.company == "Acme & Co.").one()
    assert (acme.first_name, acme.last_name) == ("Acme & Co.", None)  # the firm is the name
    assert (acme.website, acme.phone, acme.status.name) == ("acme.in", "+91 90000 00001", "New")
    assert _notes(db) == {"Acme & Co.": ["Asked to send details."], "Globex LLP": ["No answer."]}
    assert {n.author.name for n in db.query(LeadNote)} == {"Asha"}


def test_a_phone_cell_with_two_numbers_and_labels_is_split_and_nothing_is_lost(
        client, auth_headers, db):
    headers = auth_headers()
    labelled = "+91 90000 00003 (Kolkata) / +91 90000 00004 (Pune, a very long contact name)"

    _, report = _upload(client, headers, _xlsx(
        STYLE_A,
        ["Two", "two.in", "+91 90000 00001 / 0161-4600002", "No answer."],
        ["Labels", "labels.in", labelled, "Call back."],
        ["Three", "No website", "+91 421 2000005 / 2000006 / 2000007", None],
        ["Mail only", "mail.in", "No number published, Hello@Mail.in only", "Email them."],
        ["Nothing", "nothing.in", "No number found", "No answer."]))

    assert (report["added"], report["skipped"]) == (4, 1)
    assert (report["rows"][4]["name"], report["rows"][4]["reason"]) == ("Nothing", "no contact info")
    leads = {l.company: l for l in db.query(Lead)}
    assert {name: (l.phone, l.phone_2, l.email, l.website) for name, l in leads.items()} == {
        "Two": ("+91 90000 00001", "0161-4600002", None, "two.in"),
        "Labels": ("+91 90000 00003", "+91 90000 00004", None, "labels.in"),
        "Three": ("+91 421 2000005", "2000006", None, None),
        "Mail only": (None, None, "hello@mail.in", "mail.in"),
    }
    assert _notes(db) == {
        "Two": ["No answer."],
        "Labels": [f"Call back.\n\nPhone in the file: {labelled}"],
        "Three": ["Phone in the file: +91 421 2000005 / 2000006 / 2000007"],
        "Mail only": ["Email them.\n\nPhone in the file: No number published, Hello@Mail.in only"],
    }


def test_two_firms_that_share_a_number_stay_two_leads(client, auth_headers, db):
    headers = auth_headers()
    sheet = _xlsx(
        STYLE_B,
        ["Mandal & Associates", "+91 90000 00001", "mandal.in", "Asked to send details."],
        ["Dhola & Associates", "+91 90000 00001 / +91 90000 00002", "dhola.in", "No answer."],
        ["Third Firm", "+91 90000 00001", "third.in", "Not interested."],
        ["MANDAL AND ASSOCIATES", "+91 90000 00001", "mandal.in", "Called again."])

    _, report = _upload(client, headers, sheet)

    assert [(r["result"], r["reason"]) for r in report["rows"]] == [
        ("added", ""),
        ("added", ""),
        # Its only number is another firm's: the user decides, nothing is mixed up.
        ("skipped", "shares its number with Mandal & Associates"),
        ("skipped", "duplicate of row 2 in this file (merged)"),
    ]
    dhola = db.query(Lead).filter(Lead.company == "Dhola & Associates").one()
    assert (dhola.phone, dhola.phone_2) == ("+91 90000 00002", "+91 90000 00001")
    assert _notes(db) == {"Mandal & Associates": ["Asked to send details.", "Called again."],
                          "Dhola & Associates": ["No answer."]}


def test_a_later_sheet_adds_its_note_to_the_same_lead_and_a_reupload_adds_nothing(
        client, auth_headers, db):
    headers = auth_headers()
    first = _xlsx(
        STYLE_A,
        ["Acme & Co.", "acme.in", "+91 90000 00001", "No answer."],
        ["Mandal", "mandal.in", "+91 90000 00003", "No answer."],
        ["Dhola", "dhola.in", "+91 90000 00003 / +91 90000 00004", "Busy."])
    _upload(client, headers, first)
    acme = db.query(Lead).filter(Lead.company == "Acme & Co.").one()
    client.patch(f"/leads/{acme.uuid}", json={"status": "Interested"}, headers=headers)

    _, again = _upload(client, headers, first)
    assert (again["added"], again["updated"], again["skipped"]) == (0, 0, 3)
    assert {r["reason"] for r in again["rows"]} == {"already in CRM, nothing new"}

    _, later = _upload(client, headers, _xlsx(
        STYLE_B, ["Acme and Company", "+91 90000 00001", "acme.in", "MEETING BOOKED."]))
    assert [(r["result"], r["filled"]) for r in later["rows"]] == [("updated", ["notes"])]
    assert _notes(db) == {"Acme & Co.": ["No answer.", "MEETING BOOKED."],
                          "Mandal": ["No answer."], "Dhola": ["Busy."]}
    db.refresh(acme)
    assert acme.status.name == "Interested"  # sales work is never changed
