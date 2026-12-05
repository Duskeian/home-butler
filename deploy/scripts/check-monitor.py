import io, json, os, runpy, tempfile, time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

with tempfile.TemporaryDirectory() as temp:
    config = Path(temp) / "config"
    config.write_text(json.dumps({"site_b": "test", "ingest": "test"}))
    os.environ.update(HOUSEHOLD_STATE=temp, HOUSEHOLD_CONFIG=str(config))
    ns = runpy.run_path(str(Path(__file__).resolve().with_name("monitor.py")))
    runtime = ns["tick"].__globals__
    now = int(time.time())
    runtime["probe_due"] = now + 1000
    runtime["started"] = now - 600
    ns["put"]("site_a_last", now - 400)
    ns["tick"]()
    ns["tick"]()
    db = runtime["db"]
    assert db.execute("select count(*) from alerts where id like 'offline-%'").fetchone() == (1,)
    assert ns["get"]("site_a_episode")

    def heartbeat(payload):
        replies = []
        request = SimpleNamespace(path="/heartbeat", authorized=lambda _: True,
                                  headers={"Content-Length": str(len(payload))},
                                  rfile=io.BytesIO(payload), respond=replies.append)
        ns["Handler"].do_POST(request)
        assert replies == [204]

    heartbeat(b"{}")
    assert ns["get"]("recovery") == 1
    heartbeat(b"{}")
    assert ns["get"]("recovery") == 1
    ns["put"]("site_a_last", now - 60)
    heartbeat(b"{}")
    assert ns["get"]("site_a_episode") is None
    assert db.execute("select count(*) from alerts where id like 'recovered-%'").fetchone() == (1,)

    class Clock:
        @staticmethod
        def fromtimestamp(_, zone):
            return datetime(2026, 12, 1, 9, 10, tzinfo=zone)

    runtime["datetime"] = Clock
    heartbeat(b'{"date":"2026-12-01","state":"send_failed"}')
    assert ns["get"]("gas")["state"] == "send_failed"
    ns["tick"]()
    ns["tick"]()
    assert db.execute("select count(*) from alerts where id like 'gas-%'").fetchone() == (1,)
    assert not (Path(temp) / "live").exists()
    db.close()
print("Passed: outage, de-duplication, two-heartbeat recovery, gas failure classification")
