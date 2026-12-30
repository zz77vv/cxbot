from argparse import Namespace
import json
from scripts import healthcheck as hc


def test_quiet_cycle(tmp_path, monkeypatch, capsys):
    checks = {"service": True, "database": True, "heartbeat": True}
    sent = []
    now = [100000]
    monkeypatch.setattr(hc.time, "time", lambda: now[0])
    monkeypatch.setattr(hc, "check_service", lambda s: (checks["service"], "service"))
    monkeypatch.setattr(hc, "check_database", lambda p: (checks["database"], "database"))
    monkeypatch.setattr(hc, "check_logs", lambda *a: (False, "noise", 99))
    monkeypatch.setattr(hc, "check_heartbeat", lambda p: (checks["heartbeat"], "stale"))
    monkeypatch.setattr(hc, "send_admin_message", lambda t, i, msg: sent.append(msg))
    def run(delay=300, dry=False):
        now[0] += delay
        hc._run(Namespace(service="cxbot.service", dry_run=dry), tmp_path,
                {"HEALTH_QUIET":"1", "ADMIN_ID":"123"}, "123456:"+"A"*36)
        return json.loads(capsys.readouterr().out)["notify"]["kind"]
    assert run() == ""
    checks["service"] = False
    assert run() == ""
    checks["service"] = True
    assert run() == ""
    checks["heartbeat"] = False
    assert run(dry=True) == ""
    assert run() == ""
    assert run() == "故障"
    assert run(7200) == ""
    checks["heartbeat"] = True
    assert run() == "恢复"
    assert run() == ""
    checks["database"] = False
    assert run() == "故障"
    assert run(86400) == ""
    checks["database"] = True
    assert run() == "恢复"
    monkeypatch.setattr(hc, "check_heartbeat", lambda p: (False, "后台任务或轮询停止 1 项"))
    assert run() == "故障"
    assert len(sent) == 5
