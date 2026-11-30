"""kind/ci/register-model.yaml trains the e2e model and registers it in MLflow
with a signature and an input example, the rows scripts/e2e-runtime.py expects
the gateway's model input example route to serve. The Job's script runs here
against MLflow in a temporary folder (a SQLite file with artifacts beside it, no
object store, no server) with the
MLflow release the e2e MLflow image pins."""

import json
import os
import re
import subprocess
import sys

import mlflow
import numpy as np
import pytest
import sklearn
import yaml

from test_e2e_runtime import e2e
from test_mlflow_server import server_version
from test_production_deploy import ROOT


def job_script() -> str:
    job = yaml.safe_load((ROOT / "kind/ci/register-model.yaml").read_text())
    container = job["spec"]["template"]["spec"]["containers"][0]
    assert container["command"][:2] == ["python", "-c"]
    return container["command"][2]


@pytest.fixture(scope="module")
def registered(tmp_path_factory):
    folder = tmp_path_factory.mktemp("mlflow")
    uri = f"sqlite:///{folder / 'mlflow.db'}"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MLFLOW_", "AWS_"))}
    env["MLFLOW_TRACKING_URI"] = uri
    result = subprocess.run([sys.executable, "-c", job_script()], cwd=folder, env=env, capture_output=True, text=True, timeout=300)
    assert result.returncode == 0, result.stderr[-2000:]
    assert "registered" in result.stdout
    # Artifacts default to ./mlruns, relative to the folder the script ran in.
    previous = os.getcwd()
    os.chdir(folder)
    mlflow.set_tracking_uri(uri)
    mlflow.set_registry_uri(uri)
    try:
        yield folder
    finally:
        mlflow.set_tracking_uri(None)
        mlflow.set_registry_uri(None)
        os.chdir(previous)


def test_lane_runs_the_mlflow_release_of_the_e2e_image():
    assert mlflow.__version__ == server_version()
    pinned = re.search(r"scikit-learn==(\S+)", (ROOT / "mlflow" / "Dockerfile").read_text())
    assert pinned and sklearn.__version__ == pinned.group(1)
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    assert f"mlflow=={server_version()} scikit-learn=={pinned.group(1)}" in workflow


def test_e2e_model_has_a_signature(registered):
    info = mlflow.models.get_model_info("models:/e2e-iris/1")
    assert info.signature is not None, "e2e-iris logged without a signature"
    assert json.loads(info.signature.inputs.to_json()) == [{"type": "tensor", "tensor-spec": {"dtype": "float64", "shape": [-1, 4]}}]
    assert json.loads(info.signature.outputs.to_json())[0]["tensor-spec"]["shape"] == [-1]


def test_e2e_model_has_the_input_example_the_e2e_step_expects(registered):
    info = mlflow.models.get_model_info("models:/e2e-iris/1")
    assert info.saved_input_example_info is not None, "e2e-iris logged without an input example"
    folder = mlflow.artifacts.download_artifacts(artifact_uri="models:/e2e-iris/1", dst_path=str(registered / "download"))
    with open(os.path.join(folder, "MLmodel")) as handle:
        saved = yaml.safe_load(handle)["saved_input_example_info"]
    # The file the gateway serves to the console.
    with open(os.path.join(folder, saved["serving_input_path"])) as handle:
        assert json.load(handle) == {"inputs": e2e.IRIS_INPUT_EXAMPLE}
    model = mlflow.pyfunc.load_model("models:/e2e-iris/1")
    assert [int(c) for c in model.predict(np.array(e2e.IRIS_INPUT_EXAMPLE))] == e2e.IRIS_INPUT_EXAMPLE_CLASSES
