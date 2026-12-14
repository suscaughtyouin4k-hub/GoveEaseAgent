"""Operations scripts: backfill is additive and idempotent."""
import importlib.util
from pathlib import Path

from conftest import LEGACY_APP, call

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_backfill_indexes_legacy_applications_once(env, capsys):
    backfill = _load("backfill_application_index")
    apps_before = env.ddb.Table("workshop-govease-applications").scan()["Items"]
    assert backfill.main(dry_run=False) == 0
    assert backfill.main(dry_run=False) == 0
    out = capsys.readouterr().out
    assert "created 1, already indexed 0" in out and "created 0, already indexed 1" in out
    assert env.ddb.Table("workshop-govease-applications").scan()["Items"] == apps_before
    env.records.put_item(Item={"pk": "USER#admin-sub", "sk": "META", "user_id": "admin-sub",
                               "role": "ADMIN", "status": "ACTIVE", "version": 1})
    listed = call("list_applications", "admin-sub", citizen_id="CIT-01")["applications"]
    assert [a["application_id"] for a in listed] == [LEGACY_APP["application_id"]]
