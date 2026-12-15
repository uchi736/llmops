"""App experiments stay local even with an old .env pointing at HQ."""

import os
import re
from pathlib import Path
from uuid import uuid4


def workspace():
    parts = [
        os.environ.get(k) or default
        for k, default in (("FRONT_NAME", "front-a"), ("APP_ID", "default"), ("NODE_ID", "default"))
    ]
    if not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", p) for p in parts):
        raise ValueError("invalid FRONT_NAME / APP_ID / NODE_ID")
    root = Path(os.getenv("OUT_DIR", "/out")).resolve()
    directory = root.joinpath("apps", *parts)
    if directory.resolve() != directory:
        raise ValueError("unexpected link in app workspace")
    return directory


def new_artifact(name):
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+", name) or name in (".", ".."):
        raise ValueError("invalid artifact name")
    folder = workspace() / "runs" / uuid4().hex
    folder.mkdir(mode=0o700, parents=True)
    return str(folder / name)


def configure(mlflow, experiment=None):
    directory = workspace()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    uri = "sqlite:///" + str(directory / "tracking.db")
    mlflow.set_tracking_uri(uri)
    mlflow.set_registry_uri(uri)
    if experiment:
        existing = mlflow.get_experiment_by_name(experiment)
        root = (directory / "artifacts").as_uri()
        if existing is None:
            mlflow.create_experiment(experiment, artifact_location=f"{root}/{uuid4().hex}")
        elif not existing.artifact_location.startswith(root + "/"):
            raise ValueError("unexpected artifact location")
        mlflow.set_experiment(experiment)
