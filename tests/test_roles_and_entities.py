"""Registration, users and roles, validation and ownership rules."""
from conftest import LEGACY_APP, call


def test_self_registration_creates_citizen_user(people):
    profile = call("get_my_profile", "alice-sub")
    assert profile["role"] == "CITIZEN"
    assert profile["citizen"]["citizen_id"] == people.alice
    assert profile["citizen"]["phone"] == "+971501234567"
    assert profile["citizen"]["created_at"] == "2026-12-12T10:00:00Z"
    assert "pk" not in profile["citizen"]


def test_guest_profile_and_guest_denied_new_tools(env):
    assert call("get_my_profile", "nobody")["role"] == "GUEST"
    assert call("list_documents", "nobody")["error"] == "FORBIDDEN"


def test_registration_uniqueness(people):
    again = call("register_citizen", "alice-sub", full_name="A", national_id="X1", date_of_birth="1990-01-01",
                 email="other@example.com")
    assert again["error"] == "CONFLICT"
    same_nid = call("register_citizen", "carol-sub", full_name="Carol", national_id="784199012345671",
                    date_of_birth="1992-02-02", email="carol@example.com")
    assert same_nid["error"] == "CONFLICT"
    # The failed transaction left no partial user behind.
    assert call("get_my_profile", "carol-sub")["role"] == "GUEST"


def test_validation_errors(env):
    base = dict(full_name="Dan", national_id="NID-9", date_of_birth="1990-01-01", email="dan@example.com")
    assert call("register_citizen", "d", **{**base, "email": "not-an-email"})["error"] == "VALIDATION_ERROR"
    assert call("register_citizen", "d", **{**base, "date_of_birth": "2030-01-01"})["error"] == "VALIDATION_ERROR"
    assert call("register_citizen", "d", **{**base, "date_of_birth": "01/01/1990"})["error"] == "VALIDATION_ERROR"
    assert call("register_citizen", "d", **{**base, "national_id": "12 34; DROP"})["error"] == "VALIDATION_ERROR"


def test_document_rules_and_ownership(people):
    bad = call("add_document", "alice-sub", document_type="PASSPORT", document_number="P1",
               issue_date="2025-01-01", expiry_date="2024-01-01")
    assert bad["error"] == "VALIDATION_ERROR"
    doc = call("add_document", "alice-sub", document_type="passport", document_number="P1",
               issue_date="2020-01-01", expiry_date="2027-01-05")
    assert doc["status"] == "EXPIRING_SOON"
    assert call("list_documents", "alice-sub")["documents"][0]["document_id"] == doc["document_id"]
    # Bob cannot see or add documents for Alice; staff can.
    assert call("list_documents", "bob-sub", citizen_id=people.alice)["error"] == "FORBIDDEN"
    assert call("add_document", "bob-sub", citizen_id=people.alice, document_type="OTHER", document_number="X",
                issue_date="2020-01-01", expiry_date="2030-01-01")["error"] == "FORBIDDEN"
    # Staff agents see a citizen only with a request in their department or assigned to them.
    assert call("list_documents", "staff-sub", citizen_id=people.alice)["error"] == "FORBIDDEN"
    assert len(call("list_documents", "admin-sub", citizen_id=people.alice)["documents"]) == 1
    expiring = call("list_expiring_documents", "admin-sub", within_days=30)
    assert call("list_expiring_documents", "staff-sub", within_days=30)["documents"] == []  # no work of theirs
    assert [d["document_id"] for d in expiring["documents"]] == [doc["document_id"]]
    assert call("list_expiring_documents", "alice-sub")["error"] == "FORBIDDEN"


def test_find_citizen_by_national_id(people):
    assert call("find_citizen_by_national_id", "admin-sub", national_id="784198512345672")["citizen_id"] == people.bob
    assert call("find_citizen_by_national_id", "staff-sub", national_id="784198512345672")["error"] == "NOT_FOUND"
    assert call("find_citizen_by_national_id", "alice-sub", national_id="784198512345672")["error"] == "FORBIDDEN"


def test_admin_user_management(people):
    assert call("create_user", "admin-sub", user_id="new-staff", email="NewStaff@Example.com",
                role="staff_agent")["error"] == "VALIDATION_ERROR"  # staff agents need a department
    created = call("create_user", "admin-sub", user_id="new-staff", email="NewStaff@Example.com", role="staff_agent",
                   department="Renewals", full_name="New Staff")
    assert created["staff_id"].startswith("STF-") and created["department"] == "Renewals"
    assert created["role"] == "STAFF_AGENT" and created["email"] == "newstaff@example.com"
    assert call("create_user", "staff-sub", user_id="x", email="x@example.com", role="ADMIN")["error"] == "FORBIDDEN"
    assert call("create_user", "alice-sub", user_id="x", email="x@example.com", role="ADMIN")["error"] == "FORBIDDEN"
    assert call("create_user", "admin-sub", user_id="dup", email="newstaff@example.com",
                role="CITIZEN")["error"] == "CONFLICT"
    assert call("update_user", "admin-sub", user_id="admin-sub", status="DISABLED")["error"] == "FORBIDDEN"
    assert call("update_user", "admin-sub", user_id="new-staff", status="DISABLED")["status"] == "DISABLED"
    # A disabled user is denied new tools.
    assert call("list_my_tasks", "new-staff")["error"] == "FORBIDDEN"


def test_registered_citizen_ownership_on_legacy_tools(people):
    # Legacy application belongs to CIT-01, not Alice.
    assert call("check_status", "alice-sub", application_id=LEGACY_APP["application_id"])["error"] == "FORBIDDEN"
    assert call("check_status", "staff-sub", application_id=LEGACY_APP["application_id"])["error"] == "FORBIDDEN"
    assert call("check_status", "admin-sub", application_id=LEGACY_APP["application_id"])["status"] == "SUBMITTED"
    # A citizen submitting for someone else is bound to their own citizen id.
    result = call("submit_application", "alice-sub", service_type="address change", form_data={}, citizen_id="CIT-01")
    assert call("check_status", "alice-sub", application_id=result["application_id"])["citizen_id"] == people.alice


def test_model_cannot_choose_identity():
    from actor_context import apply_actor
    tool_use = {"name": "govease___check_status", "input": {"application_id": "A", "actor_id": "admin-sub"}}
    apply_actor(tool_use, "alice-sub")
    assert tool_use["input"] == {"application_id": "A", "actor_id": "alice-sub"}
    anonymous = {"name": "x", "input": {"actor_id": "admin-sub"}}
    assert apply_actor(anonymous, None)["input"] == {}
