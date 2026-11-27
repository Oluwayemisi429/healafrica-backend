import json, pathlib
W = pathlib.Path(__file__).resolve().parents[1] / "workflows"


def test_workflow_files_are_valid_and_wired():
    for f in ("process_registration.json", "retry_failed_runs.json", "error_alert.json"):
        w = json.load(open(W / f))
        names = {n["name"] for n in w["nodes"]}
        assert len(names) == len(w["nodes"])
        for a, v in w["connections"].items():
            assert a in names
            assert all(l["node"] in names for outs in v["main"] for l in outs)


def test_process_workflow_checks_signature_before_doing_anything():
    w = json.load(open(W / "process_registration.json"))
    c = w["connections"]
    assert c["Verify signature"]["main"][0][0]["node"] == "Signature valid?"
    assert c["Signature valid?"]["main"][0][0]["node"] == "Run AI assessment"       # true branch
    assert c["Signature valid?"]["main"][1][0]["node"] == "Stop: bad signature"     # false branch
    hook = next(n for n in w["nodes"] if n["name"] == "Registration received")
    assert hook["parameters"]["authentication"] == "headerAuth" and hook["parameters"]["responseMode"] == "onReceived"
    for name in ("Run AI assessment", "Run matching"):
        n = next(n for n in w["nodes"] if n["name"] == name)
        assert n["retryOnFail"] and n["maxTries"] == 3
