import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from recruiting import services


def test_fp_sched_1_serves_utc_autofill_as_external_script(client, login):
    response = client.get("/static/app.js")
    assert response.status_code == 200
    script = response.get_data(as_text=True)
    assert "Date.UTC(" in script
    for component in ("FullYear", "Month", "Date", "Hours", "Minutes"):
        assert f".getUTC{component}()" in script
        assert f".get{component}()" not in script
    assert not re.search(r"new\s+Date\s*\(\s*d\[0\]", script)
    assert ".setMinutes(" not in script
    assert 'startInput.addEventListener("change",' in script

    assert login("acme").status_code == 302
    dashboard = client.get("/employer/")
    assert dashboard.status_code == 200
    assert "script-src 'self'" in dashboard.headers["Content-Security-Policy"].split("; ")
    page = dashboard.get_data(as_text=True)
    assert re.findall(r"<script\b[^>]*>.*?</script>", page, re.DOTALL) == [
        '<script src="/static/app.js" defer></script>'
    ]
    assert 'data-slot-start="true"' in page
    assert 'data-slot-end="true"' in page


def test_fp_sched_1_shanghai_slot_across_browser_dst(client, login, db, ids, monkeypatch):
    monkeypatch.setattr(services, "utc_now", lambda: datetime(2027, 3, 1, tzinfo=timezone.utc))
    assert login("acme").status_code == 302
    form = {"job_id": ids["backend"], "start_at": "2027-03-14T01:45"}
    before = db.execute("SELECT COUNT(*) FROM interview_slots").fetchone()[0]

    response = client.post("/employer/slots", data={**form, "end_at": "2027-03-14T02:15"})
    assert response.status_code == 302
    slot = db.execute("SELECT start_at, end_at FROM interview_slots ORDER BY id DESC LIMIT 1").fetchone()
    assert tuple(slot) == ("2027-03-13T17:45:00+00:00", "2027-03-13T18:15:00+00:00")
    start, end = map(datetime.fromisoformat, slot)
    assert (end - start).total_seconds() == 1800

    response = client.post("/employer/slots", data={**form, "end_at": "2027-03-14T03:15"})
    assert response.status_code == 400
    assert b"Interview slots must be exactly 30 minutes" in response.data
    assert db.execute("SELECT COUNT(*) FROM interview_slots").fetchone()[0] == before + 1


@pytest.mark.parametrize("zone", ["America/New_York", "Europe/London", "Asia/Shanghai"])
def test_fp_sched_1_autofill_change_event_in_browser_timezone(zone):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Optional JavaScript execution requires Node.js")

    cases = [
        ("2027-03-14T01:45", "2027-03-14T02:15"),
        ("2027-11-07T01:45", "2027-11-07T02:15"),
        ("2027-03-28T00:45", "2027-03-28T01:15"),
        ("2027-12-31T23:45", "2028-01-01T00:15"),
        ("2028-02-28T23:45", "2028-02-29T00:15"),
        ("2028-02-29T23:45", "2028-03-01T00:15"),
        ("0099-12-31T23:45", "0100-01-01T00:15"),
        ("0096-02-29T23:45", "0096-03-01T00:15"),
        ("9999-12-31T23:29", "9999-12-31T23:59"),
        ("9999-12-31T23:45", ""),
        ("2027-02-30T01:45", None),
        ("2027-13-01T01:45", None),
        ("2027-03-14T24:00", None),
        ("2027-03-14T01:60", None),
        ("0000-01-01T00:00", None),
        ("2027-03-14T01:45Z", None),
        ("", None),
    ]
    app_js = Path(__file__).resolve().parents[2] / "recruiting" / "static" / "app.js"
    result = subprocess.run(
        [node, "-", str(app_js), json.dumps(cases)],
        input="""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const [path, cases] = process.argv.slice(2);
const timeZone = new Intl.DateTimeFormat().resolvedOptions().timeZone;
assert.equal(timeZone, new Intl.DateTimeFormat("en", { timeZone: process.env.TZ })
  .resolvedOptions().timeZone);
const handlers = new Map();
const start = { addEventListener: (type, callback) => handlers.set(type, callback) };
const end = {};
const inputs = {
  'input[data-slot-start="true"]': start,
  'input[data-slot-end="true"]': end
};
const document = {
  addEventListener: (type, callback) => handlers.set(type, callback),
  querySelector: (selector) => inputs[selector],
  querySelectorAll: () => []
};
vm.runInNewContext(fs.readFileSync(path, "utf8"), { document });
handlers.get("DOMContentLoaded")();
for (const [value, expected] of JSON.parse(cases)) {
  start.value = value;
  end.value = "existing end";
  handlers.get("input")?.();
  assert.equal(end.value, "existing end");
  handlers.get("change")();
  assert.equal(end.value, expected ?? "existing end", value);
  console.log(`${value} -> ${expected || '""'}`);
}
""",
        env={**os.environ, "TZ": zone},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    print(f"TZ={zone}\n{result.stdout}", end="")
