"""The Compose gateway keeps engineering blog images with its own object-store
user, created by objectstore-init.py, that can put, get and delete objects under
media/ in kionga-blog-media and nothing else. It never holds the store's root keys,
on any Compose path: local, public, and either with the OpenBao secrets profile.

The fake store below evaluates policies the way the real one does for the calls
the user makes (allow when an Allow statement names the action and a matching
resource, otherwise AccessDenied), so the tests check what the user can do, not
only which policy text was sent."""

import fnmatch
import importlib.util
import io
import json
import re
import os
import shutil
import subprocess

import pytest
import yaml
from botocore.exceptions import ClientError

from test_local_bootstrap import component
from test_sso import PUBLIC_ENV, ROOT, compose_config

spec = importlib.util.spec_from_file_location("objectstore_init", ROOT / "objectstore-init.py")
init = importlib.util.module_from_spec(spec)
spec.loader.exec_module(init)

USER_VARS = ("BLOG_MEDIA_OBJECTSTORE_ACCESS_KEY", "BLOG_MEDIA_OBJECTSTORE_SECRET_KEY")
GATEWAY_VARS = ("KIONGA_BLOG_MEDIA_S3_ACCESS_KEY", "KIONGA_BLOG_MEDIA_S3_SECRET_KEY")
ROOT_KEYS = {"OBJECTSTORE_ACCESS_KEY": "root-access-for-this-test", "OBJECTSTORE_SECRET_KEY": "root-secret-for-this-test"}
USER_KEYS = {"BLOG_MEDIA_OBJECTSTORE_ACCESS_KEY": "blog-access-for-this-test",
             "BLOG_MEDIA_OBJECTSTORE_SECRET_KEY": "blog-secret-for-this-test"}
needs_compose = pytest.mark.skipif(not shutil.which("docker"), reason="Docker Compose is required for config validation")


def denied(operation):
    return ClientError({"Error": {"Code": "AccessDenied"}}, operation)


class FakeStore:
    """Policies, users and objects of an S3-compatible store with its admin API."""

    def __init__(self):
        self.policies, self.users, self.attached = {}, {}, {}
        self.objects = {}
        self.admin_calls = []

    def admin(self, path, query, body=b""):
        self.admin_calls.append((path, query, body))
        if path == "add-canned-policy":
            self.policies[query["name"]] = json.loads(body)
        elif path == "add-user":
            self.users[query["accessKey"]] = json.loads(body)
        elif path == "set-user-or-group-policy":
            assert query["policyName"] in self.policies and query["userOrGroup"] in self.users
            self.attached[query["userOrGroup"]] = query["policyName"]
        else:
            raise AssertionError(f"unexpected admin call {path}")

    def state(self):
        return json.dumps([self.policies, self.users, self.attached, sorted(self.objects)], sort_keys=True)

    def client(self, access_key=None, secret_key=None):
        return FakeClient(self, access_key, secret_key)


class FakeClient:
    """access_key None is the root user."""

    def __init__(self, store, access_key, secret_key):
        self.store, self.access_key, self.secret_key = store, access_key, secret_key

    def allow(self, action, resource, operation):
        if self.access_key is None:
            return
        user = self.store.users.get(self.access_key)
        if not user or user["secretKey"] != self.secret_key or user["status"] != "enabled":
            raise ClientError({"Error": {"Code": "InvalidAccessKeyId"}}, operation)
        policy = self.store.policies[self.store.attached[self.access_key]]
        for statement in policy["Statement"]:
            if statement["Effect"] == "Allow" and any(fnmatch.fnmatchcase(action, a) for a in statement["Action"]) \
                    and any(fnmatch.fnmatchcase(resource, r) for r in statement["Resource"]):
                return
        raise denied(operation)

    def put_object(self, Bucket, Key, Body):
        self.allow("s3:PutObject", f"arn:aws:s3:::{Bucket}/{Key}", "PutObject")
        self.store.objects[(Bucket, Key)] = Body

    def get_object(self, Bucket, Key):
        self.allow("s3:GetObject", f"arn:aws:s3:::{Bucket}/{Key}", "GetObject")
        if (Bucket, Key) not in self.store.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.store.objects[(Bucket, Key)])}

    def delete_object(self, Bucket, Key):
        self.allow("s3:DeleteObject", f"arn:aws:s3:::{Bucket}/{Key}", "DeleteObject")
        self.store.objects.pop((Bucket, Key), None)

    def list_objects_v2(self, Bucket, MaxKeys):
        self.allow("s3:ListBucket", f"arn:aws:s3:::{Bucket}", "ListObjectsV2")
        return {"Contents": [{"Key": key} for bucket, key in self.store.objects if bucket == Bucket][:MaxKeys]}


def ensure(store, access_key="blog-id", secret_key="blog-secret", user=None):
    init.ensure_blog_media_user("http://store", store.client(), store.admin, access_key, secret_key,
                                user=user or store.client(access_key, secret_key))


# The policy ----------------------------------------------------------------------

def test_policy_is_exactly_put_get_and_delete_under_media_in_the_blog_bucket():
    assert init.BLOG_MEDIA_POLICY == {
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Allow",
            "Action": ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"],
            "Resource": ["arn:aws:s3:::kionga-blog-media/media/*"],
        }],
    }
    assert init.BLOG_MEDIA_BUCKET in init.BUCKETS
    assert init.BLOG_MEDIA_POLICY_NAME != init.READER_POLICY_NAME


def test_policy_actions_are_the_ones_the_gateway_media_store_uses():
    # platform go/internal/editorial/mediastore.go: S3Store signs one request per
    # call, at "media/" + key in one bucket. A new call there needs a new action here.
    source = (component("platform") / "go/internal/editorial/mediastore.go").read_text()
    store = source[source.index("type S3Store struct"):]
    methods = set(re.findall(r"s\.do\(ctx, http\.Method(\w+),", store))
    assert methods == {"Put", "Get", "Delete"}, "the gateway's media store changed its S3 calls"
    [statement] = init.BLOG_MEDIA_POLICY["Statement"]
    assert sorted(statement["Action"]) == sorted(f"s3:{method}Object" for method in methods)
    assert re.findall(r'Key: "([^"]*)" \+ key', store) == [init.BLOG_MEDIA_PREFIX]
    assert f'bucket = "{init.BLOG_MEDIA_BUCKET}"' in source


# What objectstore-init does --------------------------------------------------------

def test_creates_policy_then_user_then_attaches():
    store = FakeStore()
    ensure(store)
    assert [call[0] for call in store.admin_calls] == ["add-canned-policy", "add-user", "set-user-or-group-policy"]
    assert store.admin_calls[0][1] == {"name": "kionga-blog-media"}
    assert json.loads(store.admin_calls[0][2]) == init.BLOG_MEDIA_POLICY
    assert json.loads(store.admin_calls[1][2]) == {"secretKey": "blog-secret", "status": "enabled"}
    assert store.admin_calls[2][1] == {"policyName": "kionga-blog-media", "userOrGroup": "blog-id", "isGroup": "false"}


def test_the_user_can_keep_media_and_do_nothing_else():
    store = FakeStore()
    ensure(store)
    assert not store.objects, "every probe is removed"
    user = store.client("blog-id", "blog-secret")
    # What the gateway does: put, get and delete media/<id>/<variant>.
    user.put_object(Bucket="kionga-blog-media", Key="media/med-abc123/960", Body=b"image")
    assert user.get_object(Bucket="kionga-blog-media", Key="media/med-abc123/960")["Body"].read() == b"image"
    user.delete_object(Bucket="kionga-blog-media", Key="media/med-abc123/960")
    store.client().put_object(Bucket="kionga-models", Key="model.pkl", Body=b"weights")
    for call in (lambda: user.put_object(Bucket="kionga-models", Key="media/x", Body=b""),
                 lambda: user.get_object(Bucket="kionga-models", Key="model.pkl"),
                 lambda: user.delete_object(Bucket="kionga-models", Key="model.pkl"),
                 lambda: user.put_object(Bucket="kionga-blog-media", Key="other/x", Body=b""),
                 lambda: user.list_objects_v2(Bucket="kionga-blog-media", MaxKeys=1)):
        with pytest.raises(ClientError, match="AccessDenied"):
            call()
    assert store.objects == {("kionga-models", "model.pkl"): b"weights"}


def test_a_rerun_changes_nothing_and_keeps_existing_media():
    store = FakeStore()
    ensure(store)
    store.client("blog-id", "blog-secret").put_object(Bucket="kionga-blog-media", Key="media/med-abc123/480", Body=b"kept")
    before = store.state()
    ensure(store)
    assert store.state() == before
    assert store.objects[("kionga-blog-media", "media/med-abc123/480")] == b"kept"


def test_probes_never_touch_an_object_they_did_not_write():
    store = FakeStore()
    existing = {("kionga-blog-media", "media/" + init.BLOG_MEDIA_CHECK_KEY): b"a",
                ("kionga-blog-media", init.BLOG_MEDIA_CHECK_KEY): b"b",
                ("kionga-models", init.BLOG_MEDIA_CHECK_KEY): b"c"}
    store.objects.update(existing)
    ensure(store)
    ensure(store)
    assert store.objects == existing


def test_a_changed_secret_takes_effect_on_the_next_run():
    store = FakeStore()
    ensure(store, secret_key="first-secret")
    ensure(store, secret_key="second-secret")
    store.client("blog-id", "second-secret").put_object(Bucket="kionga-blog-media", Key="media/a/480", Body=b"")
    with pytest.raises(ClientError, match="InvalidAccessKeyId"):
        store.client("blog-id", "first-secret").get_object(Bucket="kionga-blog-media", Key="media/a/480")


def test_refuses_a_user_with_the_root_users_reach_and_cleans_up():
    # The configuration this replaces: the gateway held the root keys.
    store = FakeStore()
    with pytest.raises(RuntimeError) as failure:
        ensure(store, user=store.client())
    message = str(failure.value)
    for reach in ("write kionga-models", "read kionga-models", "delete in kionga-models",
                  "write kionga-blog-media outside media/", "list kionga-blog-media"):
        assert reach in message
    assert not store.objects, "no probe is left behind"


def test_refuses_a_bucket_wide_policy(monkeypatch):
    wide = json.loads(json.dumps(init.BLOG_MEDIA_POLICY))
    wide["Statement"][0]["Resource"] = ["arn:aws:s3:::kionga-blog-media/*"]
    monkeypatch.setattr(init, "BLOG_MEDIA_POLICY", wide)
    store = FakeStore()
    with pytest.raises(RuntimeError, match=r"can write kionga-blog-media outside media/;"):
        ensure(store)
    assert not store.objects


def test_a_user_that_cannot_write_media_stops_the_bootstrap():
    # A store that ignores the prefix grant must fail loudly, not start a gateway
    # whose uploads all fail.
    class CannotWrite(FakeClient):
        def put_object(self, Bucket, Key, Body):
            raise denied("PutObject")

    store = FakeStore()
    with pytest.raises(ClientError, match="AccessDenied"):
        ensure(store, user=CannotWrite(store, "blog-id", "blog-secret"))
    assert not store.objects


def test_other_failures_are_not_mistaken_for_a_refusal():
    class Broken(FakeClient):
        def list_objects_v2(self, Bucket, MaxKeys):
            raise ClientError({"Error": {"Code": "InternalError"}}, "ListObjectsV2")

    store = FakeStore()
    with pytest.raises(ClientError, match="InternalError"):
        ensure(store, user=Broken(store, "blog-id", "blog-secret"))
    assert not store.objects


@pytest.mark.parametrize("reader,blog", [("same", "same"), ("root", "blog"), ("reader", "root")])
def test_every_user_needs_its_own_access_key(reader, blog):
    with pytest.raises(ValueError, match="must all differ"):
        init.distinct_users("root", reader, blog)
    init.distinct_users("root", "reader", "blog")


def test_the_bootstrap_creates_the_blog_media_user_after_the_reader():
    text = (ROOT / "objectstore-init.py").read_text()
    main = text[text.index("def bootstrap_users"):]
    assert main.index("ensure_model_reader") < main.index("ensure_blog_media_user")
    assert 'os.environ["BLOG_MEDIA_OBJECTSTORE_SECRET_KEY"]' in main


# Every Compose path gives the gateway the user, never the root keys ---------------

LOCAL = ("compose.yaml",)
PUBLIC = ("compose.yaml", "compose.public.yaml")
SECRETS = ("compose.yaml", "compose.secrets.yaml")
PUBLIC_SECRETS = ("compose.yaml", "compose.public.yaml", "compose.secrets.yaml", "compose.public.secrets.yaml")
OPENBAO_OWNED = ("DEX_KIONGA_CLIENT_SECRET", "DEX_CLIENT_SECRET", "KIONGA_LOCAL_PASSWORD", "KIONGA_CREDENTIAL_KEY",
                 "KIONGA_SANDBOX_TOKEN", "KIONGA_DESIGNER_RUNNER_TOKEN")
PATHS = {
    "local": (LOCAL, {}),
    "public": (PUBLIC, PUBLIC_ENV),
    "local-openbao": (SECRETS, {"COMPOSE_PROFILES": "secrets"}),
    "public-openbao": (PUBLIC_SECRETS, {**{k: v for k, v in PUBLIC_ENV.items() if k not in OPENBAO_OWNED},
                                        "KIONGA_SECRETS_IN_OPENBAO": "", "COMPOSE_PROFILES": "secrets"}),
}


@needs_compose
@pytest.mark.parametrize("path", PATHS)
def test_the_gateway_gets_the_blog_media_user_and_never_the_root_keys(path):
    files, env = PATHS[path]
    services = compose_config(*files, env={**env, **ROOT_KEYS, **USER_KEYS})
    gateway = services["gateway"]["environment"]
    assert [gateway[name] for name in GATEWAY_VARS] == [USER_KEYS[name] for name in USER_VARS]
    assert gateway["KIONGA_BLOG_MEDIA_BUCKET"] == init.BLOG_MEDIA_BUCKET
    leaked = [name for name, value in gateway.items() if value in ROOT_KEYS.values()]
    assert not leaked, f"the gateway holds the object store's root keys in {leaked}"
    bootstrap = services["objectstore-init"]["environment"]
    assert [bootstrap[name] for name in USER_VARS] == [USER_KEYS[name] for name in USER_VARS]
    assert bootstrap["AWS_SECRET_ACCESS_KEY"] == ROOT_KEYS["OBJECTSTORE_SECRET_KEY"], "only the bootstrap job holds root"
    assert services["gateway"]["depends_on"]["objectstore-init"]["condition"] == "service_completed_successfully"


def test_no_default_for_the_blog_media_user():
    for name in ("compose.yaml", "compose.public.yaml"):
        text = (ROOT / name).read_text()
        for var in USER_VARS:
            assert not re.search(r"\$\{" + var + r":?-", text), f"{var} must not have a default in {name}"


@needs_compose
@pytest.mark.parametrize("files", [LOCAL, PUBLIC], ids=["local", "public"])
@pytest.mark.parametrize("missing", USER_VARS)
def test_compose_stops_when_the_blog_media_user_is_not_set(files, missing, monkeypatch):
    monkeypatch.delenv(missing)
    env = {} if files == LOCAL else PUBLIC_ENV
    # compose_config supplies every required local value itself; remove this one.
    with pytest.raises(Exception) as failure:
        compose_config(*files, env={**env, missing: ""})
    assert missing in str(getattr(failure.value, "stderr", failure.value))


def test_the_public_preflight_requires_the_blog_media_user():
    preflight = (ROOT / "scripts/public-preflight.sh").read_text()
    required = next(line for line in preflight.splitlines() if line.startswith("REQUIRED="))
    overlay = (ROOT / "compose.public.yaml").read_text()  # not YAML-safe: it uses !reset
    service = overlay[overlay.index("public-preflight:"):overlay.index("  caddy:")]
    for name in USER_VARS:
        assert name in required.split("=", 1)[1].strip('"').split()
        assert "%s: ${%s:?" % (name, name) in service


def test_the_openbao_agent_renders_no_object_store_key():
    # The secrets profile moves only secrets every reader takes from a file; the
    # gateway takes its blog media keys from its environment, so they stay in .env
    # with the reader's, and the Agent never renders a root key for the gateway.
    spec = importlib.util.spec_from_file_location("openbao_agent", ROOT / "scripts/openbao_agent.py")
    agent = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent)
    names = {*agent.compose_names(), *(entry.key for entry in agent.compose_entries()),
             *(entry.file for entry in agent.compose_entries())}
    assert not [name for name in names if "OBJECTSTORE" in name or "BLOG_MEDIA" in name or "S3_" in name]
    overlay = yaml.safe_load((ROOT / "compose.secrets.yaml").read_text())["services"]["gateway"]["environment"]
    assert not set(overlay) & {*GATEWAY_VARS, *(name + "_FILE" for name in GATEWAY_VARS)}


def test_the_single_server_install_gives_the_gateway_no_object_store_keys():
    # vm/compose*.yaml runs no object store; the gateway there must not gain one's keys.
    for path in sorted((ROOT / "vm").glob("compose*.yaml")):
        services = yaml.safe_load(path.read_text()).get("services") or {}
        gateway = services.get("gateway") or {}
        text = json.dumps(gateway)
        assert not re.search(r"OBJECTSTORE|BLOG_MEDIA_S3|AWS_|S3_(ACCESS|SECRET)", text), path.name
    up = (ROOT / "vm/up.py").read_text()
    assert "OBJECTSTORE" not in up and "BLOG_MEDIA" not in up


def test_every_ci_job_using_compose_generates_the_blog_media_user():
    workflow = yaml.safe_load((ROOT / ".github/workflows/pressure.yml").read_text())
    for job in workflow["jobs"].values():
        runs = [step.get("run", "") for step in job["steps"]]
        first_compose = next((i for i, run in enumerate(runs) if "docker compose" in run), None)
        if first_compose is None:
            continue
        generator = next(i for i, run in enumerate(runs) if "BLOG_MEDIA_OBJECTSTORE_ACCESS_KEY=" in run)
        assert generator < first_compose
        for name in USER_VARS:
            assert f"{name}=" in runs[generator]
        assert runs[generator].count("add-mask") >= 7


def test_local_up_generates_and_the_wrapper_exports_the_blog_media_user():
    local_up = (ROOT / "scripts/local-up.sh").read_text()
    wrapper = (ROOT / "scripts/container.sh").read_text()
    generated = re.search(r"^LOCAL_SECRETS=\(([^)]*)\)", local_up, re.M).group(1).split()
    exported = re.search(r"\[\[ \"\$line\" =~ \^\(([^)]*)\)=", wrapper).group(1).split("|")
    for name in USER_VARS:
        assert name in generated and name in exported


def test_env_example_documents_the_blog_media_user():
    text = (ROOT / ".env.example").read_text()
    for name in USER_VARS:
        assert f"#{name}=\n" in text


# The legacy public install (public-up.sh with .env) upgrades without a manual step

def legacy_public_up(tmp_path, env_lines):
    shutil.copy(ROOT / "public-up.sh", tmp_path / "public-up.sh")
    (tmp_path / "scripts").mkdir(exist_ok=True)
    for name in ("public-preflight.sh", "container.sh"):
        shutil.copy(ROOT / "scripts" / name, tmp_path / "scripts" / name)
    for name in ("check-sandbox-runtime.sh", "local-topics.sh"):
        (tmp_path / "scripts" / name).write_text("exit 0\n")
        (tmp_path / "scripts" / name).chmod(0o755)
    if env_lines is not None:
        (tmp_path / ".env").write_text("".join(f"{k}='{v}'\n" for k, v in env_lines.items()))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "docker").write_text(f'#!/bin/sh\necho "docker $*" >>"{tmp_path}/calls"\nexit 0\n')
    (bin_dir / "docker").chmod(0o755)
    clean = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "KIONGA_LEGACY_PUBLIC_DEPLOY": "1", "KIONGA_SECRETS": "env"}
    return subprocess.run(["bash", str(tmp_path / "public-up.sh")], capture_output=True, text=True, env=clean, timeout=60)


# A public .env written before the blog media user existed: every other key it needs.
OLD_PUBLIC_ENV = {**PUBLIC_ENV, **{name: os.environ[name] for name in (
    "TRACE_PROXY_PROJECT_KEY", "TRACE_PROXY_KEYS", "SERVING_OBJECTSTORE_ACCESS_KEY", "SERVING_OBJECTSTORE_SECRET_KEY")}}


def test_legacy_public_up_adds_the_blog_media_user_to_an_old_env_once(tmp_path):
    result = legacy_public_up(tmp_path, OLD_PUBLIC_ENV)
    assert result.returncode == 0, result.stderr
    assert "public preflight: ok" in result.stdout
    text = (tmp_path / ".env").read_text()
    values = dict(re.findall(r"^(BLOG_MEDIA_OBJECTSTORE_(?:ACCESS|SECRET)_KEY)=([0-9a-f]{48})$", text, re.M))
    assert set(values) == set(USER_VARS) and len(set(values.values())) == 2
    assert all(value not in result.stdout + result.stderr for value in values.values())
    assert any(call.endswith("up -d") for call in (tmp_path / "calls").read_text().splitlines())
    assert legacy_public_up(tmp_path, None).returncode == 0
    assert (tmp_path / ".env").read_text() == text, "a second run keeps the generated user"


def test_legacy_public_up_refuses_half_a_blog_media_user(tmp_path):
    result = legacy_public_up(tmp_path, {**OLD_PUBLIC_ENV, "BLOG_MEDIA_OBJECTSTORE_ACCESS_KEY": "only-the-access-key"})
    assert result.returncode == 1
    assert "set both BLOG_MEDIA_OBJECTSTORE_ACCESS_KEY and BLOG_MEDIA_OBJECTSTORE_SECRET_KEY" in result.stderr
    assert not (tmp_path / "calls").exists()
