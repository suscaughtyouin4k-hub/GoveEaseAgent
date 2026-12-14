"""Walk-in queue and tickets at the Renewal Centre: issuing, the ticket lifecycle, estimates,
visit links, the public screen and the administrative report."""
from datetime import timedelta
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from conftest import FIXED_NOW, call, web_as
from govease_core import common

ROOT = Path(__file__).resolve().parents[1]
SVC = "SVC-ID-RENEW"


@pytest.fixture
def clock(monkeypatch):
    """A clock the test can move forward (minutes)."""
    state = {"now": FIXED_NOW}
    monkeypatch.setattr(common, "utcnow", lambda: state["now"])

    def advance(minutes):
        state["now"] += timedelta(minutes=minutes)
    return advance


def issue(cid, staff="staff-sub", **kw):
    return web_as(staff, "issue_walkin_ticket", citizen_id=cid, service_type=SVC, **kw)


def test_only_staff_in_the_portal_issue_tickets(people):
    assert call("issue_walkin_ticket", "alice-sub", citizen_id=people.alice, service_type=SVC)["error"] == "FORBIDDEN"
    assert web_as("alice-sub", "issue_walkin_ticket", citizen_id=people.alice, service_type=SVC)["error"] == "FORBIDDEN"
    assert call("issue_walkin_ticket", "staff-sub", citizen_id=people.alice, service_type=SVC)["error"] == "FORBIDDEN"
    assert issue(people.alice)["status"] == "WAITING"


def test_ticket_captures_the_visit_and_numbers_are_sequential_per_day(people, clock):
    t1 = issue(people.alice, arrival_time="09:45")
    assert (t1["ticket_number"], t1["citizen_id"], t1["service_id"], t1["arrived_at"], t1["issued_by"]) == \
           ("A-001", people.alice, SVC, "2026-12-12T09:45:00Z", "staff-sub")
    by_nid = web_as("admin-sub", "issue_walkin_ticket", national_id="784198512345672", service_type=SVC)
    assert (by_nid["ticket_number"], by_nid["citizen_id"]) == ("A-002", people.bob)
    clock(24 * 60)  # next day starts again at 001
    assert issue(people.alice)["ticket_number"] == "A-001"


@pytest.mark.parametrize("args,code", [
    ({"service_type": None}, "VALIDATION_ERROR"),
    ({"service_type": "SVC-NOPE"}, "NOT_FOUND"),
    ({"citizen_id": "CIT-MISSING"}, "NOT_FOUND"),
    ({"citizen_id": None, "national_id": "000000000000000"}, "NOT_FOUND"),
    ({"arrival_time": "10:30"}, "VALIDATION_ERROR"),  # in the future
    ({"arrival_time": "9am"}, "VALIDATION_ERROR"),
])
def test_issue_validation(people, args, code):
    base = {"citizen_id": people.alice, "service_type": SVC, **args}
    assert web_as("staff-sub", "issue_walkin_ticket", **{k: v for k, v in base.items() if v is not None})["error"] == code


def test_full_lifecycle_tracks_wait_and_service_time(people, clock):
    t = issue(people.alice)
    clock(12)
    called = web_as("staff-sub", "call_next_ticket", counter="3")
    assert (called["ticket_id"], called["status"], called["service_counter"], called["wait_seconds"]) == \
           (t["ticket_id"], "CALLED", "3", 720)
    clock(1)
    recalled = web_as("staff-sub", "recall_ticket", ticket_id=t["ticket_id"])
    assert (recalled["status"], recalled["recall_count"], recalled["service_counter"]) == ("CALLED", 1, "3")
    started = web_as("staff-sub", "start_service", ticket_id=t["ticket_id"])
    assert started["status"] == "IN_SERVICE" and started["served_by"] == "staff-sub"
    clock(8)
    done = web_as("staff-sub", "complete_service", ticket_id=t["ticket_id"], note="Renewal explained")
    assert (done["status"], done["service_seconds"]) == ("COMPLETED", 480)
    assert [h["status"] for h in done["status_history"]] == ["WAITING", "CALLED", "CALLED", "IN_SERVICE", "COMPLETED"]
    audits = [i for i in people_records(people) if i.get("entity_type") == "AUDIT" and i.get("target_id") == t["ticket_id"]]
    assert len(audits) == 5


def people_records(people):
    import boto3
    return boto3.resource("dynamodb").Table("workshop-govease-records").scan()["Items"]


def test_invalid_transitions_are_refused(people):
    t = issue(people.alice)
    tid = t["ticket_id"]
    for tool in ("recall_ticket", "start_service", "complete_service", "mark_no_show"):
        assert web_as("staff-sub", tool, ticket_id=tid)["error"] == "INVALID_TRANSITION", tool
    assert web_as("staff-sub", "cancel_ticket", ticket_id=tid, reason="Citizen left")["status"] == "CANCELLED"
    assert web_as("staff-sub", "cancel_ticket", ticket_id=tid, reason="again")["error"] == "INVALID_TRANSITION"
    assert web_as("staff-sub", "call_next_ticket", counter="1")["error"] == "NOT_FOUND"  # cancelled is not waiting
    t2 = issue(people.bob)
    web_as("staff-sub", "call_next_ticket", counter="1")
    assert web_as("staff-sub", "mark_no_show", ticket_id=t2["ticket_id"])["status"] == "NO_SHOW"
    assert web_as("staff-sub", "update_walkin_ticket", ticket_id=t2["ticket_id"], status="WAITING")["error"] == "INVALID_TRANSITION"
    # The AI agent cannot move tickets either.
    t3 = issue(people.bob)
    assert call("call_next_ticket", "staff-sub", counter="1")["error"] == "FORBIDDEN"
    assert call("cancel_ticket", "staff-sub", ticket_id=t3["ticket_id"], reason="x y z")["error"] == "FORBIDDEN"


def test_call_next_takes_oldest_and_two_counters_never_get_the_same_ticket(people):
    first, second = issue(people.alice), issue(people.bob)
    a = web_as("staff-sub", "call_next_ticket", counter="1")
    b = web_as("staff2-sub", "call_next_ticket", counter="2")
    assert (a["ticket_id"], b["ticket_id"]) == (first["ticket_id"], second["ticket_id"])


def test_stale_ticket_update_is_a_conflict(people, env):
    from govease_core.repository import Repository
    from govease_core.service import GovEase
    from govease_core import auth
    t = issue(people.alice)
    stale = Repository().get("TICKET", t["ticket_id"])
    web_as("staff-sub", "call_next_ticket", counter="1")
    actor = auth.Actor(actor_id="staff2-sub", role="STAFF_AGENT", status="ACTIVE", channel="WEB")
    with pytest.raises(Exception) as err:
        GovEase(Repository())._move_ticket(actor, stale, "CALLED", allowed_from=("WAITING",))
    assert getattr(err.value, "code", "") == "CONFLICT"


def test_estimates_use_real_service_times_only(people, clock):
    issue(people.alice), issue(people.bob)
    board = web_as("staff-sub", "queue_dashboard")
    assert board["average_service_minutes"] is None and board["estimate_basis"] is None
    assert [w["estimated_wait_minutes"] for w in board["waiting"]] == [None, None]
    t = web_as("staff-sub", "call_next_ticket", counter="1")
    web_as("staff-sub", "start_service", ticket_id=t["ticket_id"])
    clock(10)
    web_as("staff-sub", "complete_service", ticket_id=t["ticket_id"])
    issue(people.alice)
    board = web_as("staff-sub", "queue_dashboard")
    assert (board["average_service_minutes"], board["estimate_basis"], board["estimate_sample"]) == (10.0, "TODAY", 1)
    assert [(w["position"], w["estimated_wait_minutes"]) for w in board["waiting"]] == [(1, 10), (2, 20)]
    assert board["today"]["issued"] == 3 and board["today"]["completed"] == 1
    # Tomorrow, before anyone is served, the last 7 days are used.
    clock(24 * 60)
    issue(people.bob)
    board = web_as("staff-sub", "queue_dashboard")
    assert board["estimate_basis"] == "LAST_7_DAYS" and board["waiting"][0]["estimated_wait_minutes"] == 10
    assert call("queue_dashboard", "alice-sub")["error"] == "FORBIDDEN"


def test_public_queue_shows_ticket_numbers_only(people):
    t = issue(people.alice)
    issue(people.bob)
    web_as("staff-sub", "call_next_ticket", counter="4")
    screen = call("public_queue")
    assert screen["now_serving"] == [{"ticket_number": t["ticket_number"], "counter": "4", "status": "CALLED"}]
    assert [w["ticket_number"] for w in screen["waiting"]] == ["A-002"] and screen["waiting_count"] == 1
    text = str(screen)
    for secret in (people.alice, people.bob, "Alice", "Bob", "784", "staff-sub", SVC, "TICKET-"):
        assert secret not in text, secret


def test_visit_links_applications_and_gives_the_serving_staff_access(people):
    assert web_as("staff-sub", "get_citizen", citizen_id=people.alice)["error"] == "FORBIDDEN"
    t = issue(people.alice)
    web_as("staff-sub", "call_next_ticket", counter="2")
    web_as("staff-sub", "start_service", ticket_id=t["ticket_id"])
    assert "error" not in web_as("staff-sub", "get_citizen", citizen_id=people.alice)
    assert web_as("staff2-sub", "get_citizen", citizen_id=people.alice)["error"] == "FORBIDDEN"
    # Submitting for the citizen needs their consent and an identity check first.
    args = dict(service_type="SVC-ADDRESS-CHANGE", form_data={"new_address": "X"}, citizen_id=people.alice,
                confirmed=True)
    assert web_as("staff-sub", "submit_application", **args)["error"] == "FORBIDDEN"
    web_as("staff-sub", "start_assisted_session", citizen_id=people.alice, verification_method="ID_DOCUMENT_CHECKED",
           consent=True, id_number_checked="784199012345671")
    app = web_as("staff-sub", "submit_application", **args)
    assert (app["application_channel"], app["ticket_id"]) == ("WALK_IN", t["ticket_id"])
    assert web_as("staff-sub", "list_walkin_queue", status="IN_SERVICE")["tickets"][0]["application_ids"] == \
           [app["application_id"]]
    # Manual link: same citizen only, no duplicates.
    other = call("submit_application", "bob-sub", service_type="SVC-ADDRESS-CHANGE", form_data={}, citizen_id=people.bob)
    assert web_as("staff-sub", "link_ticket_application", ticket_id=t["ticket_id"],
                  application_id=other["application_id"])["error"] == "VALIDATION_ERROR"
    assert web_as("staff-sub", "link_ticket_application", ticket_id=t["ticket_id"],
                  application_id=app["application_id"])["application_ids"] == [app["application_id"]]
    done = web_as("staff-sub", "complete_service", ticket_id=t["ticket_id"], application_id=app["application_id"])
    assert done["application_ids"] == [app["application_id"]]


def test_walkin_report_for_administrators(people, clock):
    for cid in (people.alice, people.bob, people.alice):
        issue(cid)
    clock(5)
    a = web_as("staff-sub", "call_next_ticket", counter="1")
    web_as("staff-sub", "start_service", ticket_id=a["ticket_id"])
    clock(6)
    web_as("staff-sub", "complete_service", ticket_id=a["ticket_id"])
    b = web_as("staff-sub", "call_next_ticket", counter="2")
    web_as("staff-sub", "mark_no_show", ticket_id=b["ticket_id"])
    assert web_as("staff-sub", "walkin_report")["error"] == "FORBIDDEN"
    report = web_as("admin-sub", "walkin_report", date_from="2026-12-06", date_to="2026-12-12")
    day = report["days"][0]
    assert (day["date"], day["tickets"], day["completed"], day["no_show"], day["waiting"]) == ("2026-12-12", 3, 1, 1, 1)
    assert (day["average_wait_minutes"], day["max_wait_minutes"], day["average_service_minutes"]) == (8.0, 11.0, 6.0)
    assert report["counters"] == [{"counter": "1", "served": 1, "service_seconds": 360, "average_service_minutes": 6.0}]
    assert web_as("admin-sub", "walkin_report", date_from="2026-01-01", date_to="2026-12-12")["error"] == "VALIDATION_ERROR"


# ---- portal and public screen ----------------------------------------------------------------
@pytest.fixture
def desk(web):
    from conftest import sign_up_verified, staff_user, token_for, web_call
    staff_user(web, "admin@example.com", "ADMIN", name="Ada Admin")
    form = sign_up_verified(web)
    web.cid = web_call("complete_registration", token_for(web, form["email"]))["citizen"]["citizen_id"]
    return web


def _portal(email="admin@example.com"):
    from conftest import PASSWORD
    at = AppTest.from_file(str(ROOT / "web-ui" / "admin_app.py"), default_timeout=60)
    at.run()
    at.text_input(key="si_identifier").input(email)
    at.text_input(key="si_password").input(PASSWORD)
    at.button(key="si_submit").click().run()
    at.sidebar.radio(key="admin_section").set_value("adm_walkins").run()
    assert not at.exception, at.exception
    return at


def test_staff_runs_the_queue_in_the_portal(desk):
    at = _portal()
    assert list(at.radio(key="wk_view").options) == ["Queue", "Issue ticket", "Walk-in report"]
    assert "No tickets have been served recently, so no waiting time is estimated." in [c.value for c in at.caption]
    at.radio(key="wk_view").set_value("wk_issue").run()
    at.text_input(key="wk_ident").input(desk.cid)
    at.selectbox(key="wk_service").set_value(SVC)
    at.button(key="wk_issue_submit").click().run()
    assert "Ticket A-001 issued." in [s.value for s in at.success], [e.value for e in at.error]
    at.radio(key="wk_view").set_value("wk_queue").run()
    at.text_input(key="wk_my_counter").input("5")
    at.button(key="wk_call_next").click().run()
    assert "Ticket A-001 called to counter 5." in [s.value for s in at.success]
    tid = at.selectbox(key="wk_ticket").value
    at.button(key=f"wk_recall_{tid}").click().run()
    at.button(key=f"wk_start_{tid}").click().run()
    at.button(key=f"wk_complete_submit_{tid}").click().run()
    assert not at.error, [e.value for e in at.error]
    assert {m.label: m.value for m in at.metric}["Served today"] == "1"
    at.radio(key="wk_view").set_value("wk_report").run()
    assert not at.error and len(at.get("download_button")) == 2


def test_public_queue_screen(desk):
    web_as_admin = __import__("conftest").web_call
    from conftest import token_for
    token = token_for(desk, "admin@example.com")
    web_as_admin("issue_walkin_ticket", token, citizen_id=desk.cid, service_type=SVC)
    at = AppTest.from_file(str(ROOT / "web-ui" / "queue_screen.py"), default_timeout=60)
    at.run()
    assert not at.exception, at.exception
    assert at.title[0].value.startswith("Renewal Centre queue")
    rendered = str(at.dataframe[0].value)
    assert "A-001" in rendered and desk.cid not in rendered
