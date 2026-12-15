from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
RELEASE = ROOT / "kind/ci/rehearsal"


def test_cluster_rehearsal_is_isolated_and_checks_rollback():
    flow = yaml.safe_load((ROOT / ".github/workflows/kubernetes-e2e.yml").read_text())
    assert flow[True]["workflow_dispatch"]["inputs"]["rehearse"]["default"] is False
    stage = flow["jobs"]["e2e"]
    commands = "\n".join(s.get("run", "") for s in stage["steps"])
    assert "sha256sum -c" in commands and "scripts/rehearse-release.sh" in commands
    script = (ROOT / "scripts/rehearse-release.sh").read_text()
    assert "kind-kionga-e2e" in script and "GITHUB_ACTIONS" in script
    assert "pg_dump" in script and "pg_restore" in script and "createdb" in script
    assert "helm rollback" in script
    assert "function-schedule" in flow[True]["workflow_dispatch"]["inputs"]["steps"]["default"].split(",")
    assert "kubectl delete" not in script and "DROP DATABASE" not in script


def test_staged_identity_must_be_oidc_and_unprivileged():
    import runpy
    import pytest
    verify = runpy.run_path(str(RELEASE / "sso.py"))["verify_identity"]
    user = dict(subject="dex-user", email="stage@example.test", mode="oidc", roles=["user"])
    verify(user)
    for invalid in (dict(mode="local"), dict(subject=""), dict(email="other@example.test"), dict(roles=["admin"])):
        with pytest.raises(ValueError):
            verify({**user, **invalid})


def test_object_recovery_detects_missing_extra_and_changed_bytes():
    import runpy
    import pytest
    check = runpy.run_path(str(RELEASE / "objects.py"))["compare"]
    check({"a": "digest"}, {"a": "digest"})
    for restored in ({}, {"a": "changed"}, {"a": "digest", "b": "extra"}):
        with pytest.raises(ValueError):
            check({"a": "digest"}, restored)
    with pytest.raises(ValueError):
        check({}, {})

def test_login_redirects_stay_on_test_endpoints():
    import runpy
    import pytest
    mod = runpy.run_path(str(RELEASE / "sso.py"))
    redirect = mod["destination"]
    assert redirect(mod["DEX"], "/auth") == mod["DEX"] + "/auth"
    assert redirect(mod["GATEWAY"], mod["ISSUER"] + "/auth") == mod["DEX"] + "/auth"
    for value in ("//example.com/auth", "http://127.0.0.1:15556", mod["DEX"] + "@example.com/"):
        with pytest.raises(ValueError):
            redirect(mod["DEX"], value)
