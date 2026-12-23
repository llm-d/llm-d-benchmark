import pytest
import argparse

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from llmdbenchmark.results_store.store import StoreManager, StoreNotFound
from llmdbenchmark.results_store.config import ConfigManager
from llmdbenchmark.results_store.workspace import WorkspaceManager
from llmdbenchmark.interface import results
from llmdbenchmark.results_store.client import get_fallback_client, get_storage_client
from llmdbenchmark.results_store.client.gcs import GCSClient, parse_gcs_uri
from llmdbenchmark.results_store.client.gcs_proxy import GCSProxyClient
from llmdbenchmark.results_store.client.s3 import S3Client, parse_s3_uri

REMOTE_URIS = ["gs://bucket/team", "s3://bucket/team"]


def test_store_initialization(tmp_path):
    store_dir, created = StoreManager.init_store(target_dir=tmp_path)
    assert created is True
    assert store_dir.name == ".result_store"
    assert (store_dir / "config.json").exists()
    assert (store_dir / "staged.json").exists()
    assert (tmp_path / "workspaces").exists()

    root = StoreManager.find_store_root(start_path=tmp_path)
    assert root == tmp_path

    config_manager = ConfigManager(config_path=store_dir / "config.json")
    assert config_manager.get_remote("prod") == "gs://llm-d-benchmarks"
    assert config_manager.get_remote("staging") == "gs://llm-d-benchmarks-staging"
    config_manager.add_remote("test", "gs://test-bucket/prefix")
    assert config_manager.get_remote("test") == "gs://test-bucket/prefix"

    config_manager.remove_remote("test")
    with pytest.raises(ValueError):
        config_manager.get_remote("test")


def test_store_not_found(tmp_path):
    with pytest.raises(StoreNotFound):
        StoreManager.find_store_root(start_path=tmp_path)


def test_workspace_manager_add_rm(tmp_path):
    staged_file = tmp_path / "staged.json"
    workspace_manager = WorkspaceManager(staged_path=staged_file)
    assert len(workspace_manager.list_staged()) == 0

    mock_run = tmp_path / "my_run"
    mock_run.mkdir()

    workspace_manager.add_workspace(str(mock_run))
    staged = workspace_manager.list_staged()
    assert len(staged) == 1
    assert staged[0]["status"] == "staged"

    workspace_manager.remove_workspace(str(mock_run))
    assert len(workspace_manager.list_staged()) == 0


def test_workspace_manager_overrides(tmp_path):
    staged_file = tmp_path / "staged.json"
    workspace_manager = WorkspaceManager(staged_path=staged_file)

    mock_run = tmp_path / "my_run"
    mock_run.mkdir()

    overrides = {"hardware": "l4-x1"}
    workspace_manager.add_workspace(str(mock_run), overrides=overrides)

    staged = workspace_manager.list_staged()
    assert len(staged) == 1
    assert staged[0]["hardware"] == "l4-x1"


class DummyLogger:
    def log_info(self, msg):
        pass

    def log_error(self, msg):
        pass

    def log_warning(self, msg):
        pass

    def log_debug(self, msg):
        pass

    def log_plain(self, msg, emoji=None):
        print(msg)


class ResultsStatusTest:
    """Grouped tests for the results status command covering all sub-paths."""

    @patch("builtins.print")
    @patch(
        "llmdbenchmark.results_store.store.StoreManager.find_store_root",
        return_value=Path("/tmp"),
    )
    def test_status_empty(self, mock_root, mock_print):
        args = argparse.Namespace(results_command="status")
        with patch(
            "llmdbenchmark.results_store.workspace.WorkspaceManager.list_staged",
            return_value=[],
        ):
            with patch("pathlib.Path.exists", return_value=False):
                results.execute(args, DummyLogger())
                mock_print.assert_called_with(
                    "No benchmark runs found in /tmp/workspaces."
                )

    @patch("builtins.print")
    @patch(
        "llmdbenchmark.results_store.store.StoreManager.find_store_root",
        return_value=Path("/tmp"),
    )
    def test_status_staged_only(self, mock_root, mock_print):
        args = argparse.Namespace(results_command="status")
        staged_data = [
            {
                "status": "staged",
                "path": "/tmp/workspace/results/experiment1",
                "run_uid": "123456789",
                "scenario": "dummy_scenario",
                "model": "dummy_model",
                "hardware": "dummy_hardware",
            }
        ]
        with patch(
            "llmdbenchmark.results_store.workspace.WorkspaceManager.list_staged",
            return_value=staged_data,
        ):
            with patch("pathlib.Path.exists", return_value=False):
                results.execute(args, DummyLogger())
                # Verify print was called at least once indicating staged changes
                assert any(
                    "Changes to be pushed" in str(call)
                    for call in mock_print.mock_calls
                )

    @patch("builtins.print")
    @patch(
        "llmdbenchmark.results_store.store.StoreManager.find_store_root",
        return_value=Path("/tmp"),
    )
    def test_status_untracked_only(self, mock_root, mock_print):
        args = argparse.Namespace(results_command="status")
        untracked_data = {
            "run_uid": "987654321",
            "scenario": "dummy_scenario",
            "model": "dummy_model",
            "hardware": "dummy_hardware",
        }
        with patch(
            "llmdbenchmark.results_store.workspace.WorkspaceManager.list_staged",
            return_value=[],
        ):
            with patch("pathlib.Path.exists", return_value=True):
                with patch(
                    "pathlib.Path.iterdir", return_value=[Path("/tmp/workspace")]
                ):
                    with patch("pathlib.Path.is_dir", return_value=True):
                        with patch(
                            "llmdbenchmark.results_store.workspace.WorkspaceManager._parse_report",
                            return_value=untracked_data,
                        ):
                            results.execute(args, DummyLogger())
                            # Verify print was called indicating untracked results
                            assert any(
                                "Untracked results" in str(call)
                                for call in mock_print.mock_calls
                            )


@patch(
    "llmdbenchmark.results_store.store.StoreManager.find_store_root",
    return_value=Path("/tmp"),
)
def test_cli_results_add(mock_root, tmp_path):
    args = argparse.Namespace(results_command="add", paths=["dummy_path"])
    logger = DummyLogger()
    with patch(
        "llmdbenchmark.results_store.workspace.WorkspaceManager.add_workspace"
    ) as mock_add:
        with patch("pathlib.Path.exists", return_value=True):
            with patch("pathlib.Path.is_dir", return_value=True):
                with patch(
                    "llmdbenchmark.results_store.workspace.WorkspaceManager._parse_report",
                    return_value={
                        "scenario": "test",
                        "model": "test",
                        "hardware": "test-x1",
                    },
                ):
                    results.execute(args, logger)
                    mock_add.assert_called()


@patch(
    "llmdbenchmark.results_store.store.StoreManager.find_store_root",
    return_value=Path("/tmp"),
)
def test_cli_results_rm(mock_root):
    args = argparse.Namespace(results_command="rm", paths=["c6bc210e"])
    logger = DummyLogger()
    with patch(
        "llmdbenchmark.results_store.workspace.WorkspaceManager.remove_workspace"
    ) as mock_rm:
        with patch(
            "llmdbenchmark.results_store.workspace.WorkspaceManager.list_staged",
            return_value=[{"run_uid": "c6bc210e", "path": "/tmp/dummy"}],
        ):
            results.execute(args, logger)
            mock_rm.assert_called_with("/tmp/dummy")


@patch(
    "llmdbenchmark.results_store.store.StoreManager.find_store_root",
    return_value=Path("/tmp"),
)
def test_cli_add_interactive_validation_loop(mock_root, tmp_path):
    args = argparse.Namespace(results_command="add", paths=["dummy_path"])
    logger = DummyLogger()
    report_data = {"scenario": "test", "model": "test", "hardware": "missing"}

    with patch(
        "llmdbenchmark.results_store.workspace.WorkspaceManager.add_workspace",
        return_value=True,
    ) as mock_add:
        with patch("pathlib.Path.exists", return_value=True):
            with patch("pathlib.Path.is_dir", return_value=True):
                with patch(
                    "llmdbenchmark.results_store.workspace.WorkspaceManager._parse_report",
                    return_value=report_data,
                ):
                    with patch("sys.stdout.isatty", return_value=True):
                        # User inputs 'l4' (invalid, missing count), then 'l4-x1' (valid)
                        with patch("builtins.input", side_effect=["l4", "l4-x1"]):
                            results.execute(args, logger)
                            # Should have called add_workspace with overrides={"hardware": "l4-x1"}
                            mock_add.assert_called_with(
                                "dummy_path", overrides={"hardware": "l4-x1"}
                            )


@patch(
    "llmdbenchmark.results_store.store.StoreManager.find_store_root",
    return_value=Path("/tmp"),
)
def test_cli_add_interactive_empty_abort(mock_root, tmp_path):
    args = argparse.Namespace(results_command="add", paths=["dummy_path"])
    logger = DummyLogger()
    report_data = {"scenario": "test", "model": "test", "hardware": "missing"}

    with patch(
        "llmdbenchmark.results_store.workspace.WorkspaceManager.add_workspace"
    ) as mock_add:
        with patch("pathlib.Path.exists", return_value=True):
            with patch("pathlib.Path.is_dir", return_value=True):
                with patch(
                    "llmdbenchmark.results_store.workspace.WorkspaceManager._parse_report",
                    return_value=report_data,
                ):
                    with patch("sys.stdout.isatty", return_value=True):
                        with patch("builtins.input", return_value=""):
                            results.execute(args, logger)
                            mock_add.assert_not_called()


class FakeGCSBucket:
    """In-memory stand-in for a google-cloud-storage bucket."""

    def __init__(self, store):
        self.store = store

    def blob(self, name):
        return SimpleNamespace(
            name=name,
            upload_from_filename=lambda path: self.store.update(
                {name: Path(path).read_bytes()}
            ),
            download_to_filename=lambda path: Path(path).write_bytes(self.store[name]),
        )

    def list_blobs(self, prefix="", max_results=None):
        names = sorted(n for n in self.store if n.startswith(prefix))
        return [self.blob(n) for n in names[:max_results]]


class FakeS3Bucket:
    """In-memory stand-in for a boto3 S3 bucket resource."""

    def __init__(self, store):
        self.store = store
        self.objects = SimpleNamespace(filter=self._filter)

    def _filter(self, Prefix=""):
        keys = sorted(k for k in self.store if k.startswith(Prefix))
        return [SimpleNamespace(key=k) for k in keys]

    def upload_file(self, path, key):
        self.store[key] = Path(path).read_bytes()

    def download_file(self, key, path):
        Path(path).write_bytes(self.store[key])


@pytest.fixture(params=["gs", "s3"])
def backend(request):
    """Runs a test once per storage backend, each on an empty in-memory bucket."""
    store = {}
    if request.param == "gs":
        with patch("google.cloud.storage.Client") as mock_storage:
            mock_storage.return_value.bucket.return_value = FakeGCSBucket(store)
            yield SimpleNamespace(
                scheme="gs://",
                parse_uri=parse_gcs_uri,
                client=GCSClient,
                fallback=GCSProxyClient,
                store=store,
            )
    else:
        with patch("boto3.resource") as mock_resource:
            mock_resource.return_value.Bucket.return_value = FakeS3Bucket(store)
            yield SimpleNamespace(
                scheme="s3://",
                parse_uri=parse_s3_uri,
                client=S3Client,
                fallback=type(None),
                store=store,
            )


def test_parse_uri(backend):
    bucket, prefix = backend.parse_uri(f"{backend.scheme}my-bucket/some/path")
    assert bucket == "my-bucket"
    assert prefix == "some/path"

    bucket, prefix = backend.parse_uri(f"{backend.scheme}my-bucket")
    assert bucket == "my-bucket"
    assert prefix == ""

    with pytest.raises(ValueError):
        backend.parse_uri("other://my-bucket")


def test_get_storage_client(backend):
    client = get_storage_client(f"{backend.scheme}bucket/prefix")
    assert isinstance(client, backend.client)


def test_get_storage_client_unsupported():
    with pytest.raises(ValueError):
        get_storage_client("oci://registry/repo")


def test_get_fallback_client(backend):
    fallback = get_fallback_client(backend.client())
    assert isinstance(fallback, backend.fallback)


def test_client_push(backend, tmp_path):
    report_file = tmp_path / "benchmark_report_v0.2_dummy.yaml"
    report_file.touch()

    client = backend.client()
    full_uri = f"{backend.scheme}bucket/default/test/test/test/123"

    uploaded_count = client.push(full_uri, str(tmp_path))
    assert uploaded_count == 1
    assert list(backend.store) == [
        "default/test/test/test/123/benchmark_report_v0.2_dummy.yaml"
    ]


def test_client_push_root(backend, tmp_path):
    (tmp_path / "report_v0.2.yaml").touch()

    assert backend.client().push(f"{backend.scheme}bucket", str(tmp_path)) == 1
    assert list(backend.store) == ["report_v0.2.yaml"]


def test_client_push_not_found(backend, tmp_path):
    with pytest.raises(ValueError):
        backend.client().push(f"{backend.scheme}bucket/run", str(tmp_path / "missing"))


def test_client_ls_exists(backend):
    backend.store["team/default/run/report_v0.2.yaml"] = b"report"
    backend.store["team/default/run/logs/harness.log"] = b"log"
    backend.store["other/file.txt"] = b"other"

    client = backend.client()
    assert client.ls(f"{backend.scheme}bucket/team") == [
        "team/default/run/logs/harness.log",
        "team/default/run/report_v0.2.yaml",
    ]
    assert len(client.ls(f"{backend.scheme}bucket")) == 3
    assert client.exists(f"{backend.scheme}bucket/team/default/run") is True
    assert client.exists(f"{backend.scheme}bucket/team/default/missing") is False
    # A URI that names one file exists.
    file_uri = f"{backend.scheme}bucket/team/default/run/report_v0.2.yaml"
    assert client.exists(file_uri) is True


def test_client_pull(backend, tmp_path):
    source = tmp_path / "source"
    (source / "logs").mkdir(parents=True)
    (source / "report_v0.2.yaml").write_text("report")
    (source / "logs" / "harness.log").write_text("log")

    client = backend.client()
    full_uri = f"{backend.scheme}bucket/team/default/run"
    assert client.push(full_uri, str(source)) == 2

    dest = tmp_path / "dest"
    assert client.pull(full_uri, str(dest)) == 2
    assert (dest / "report_v0.2.yaml").read_text() == "report"
    assert (dest / "logs" / "harness.log").read_text() == "log"


@patch("boto3.resource")
def test_s3_client_exists(mock_resource, tmp_path):
    store = {"default/run-10/report_v0.2.yaml": b"report"}
    mock_resource.return_value.Bucket.return_value = FakeS3Bucket(store)

    client = S3Client()
    assert client.exists("s3://bucket/default/run-10") is True
    assert client.exists("s3://bucket/default/run-1") is False
    assert client.pull("s3://bucket/default/run-1", str(tmp_path)) == 0
    # The bucket root and a URI with a trailing slash are folders too.
    assert client.exists("s3://bucket") is True
    assert client.exists("s3://bucket/default/run-10/") is True


@patch("boto3.resource")
def test_s3_client_pull_file(mock_resource, tmp_path):
    store = {"default/run/report_v0.2.yaml": b"report", "default/run/other.log": b"x"}
    mock_resource.return_value.Bucket.return_value = FakeS3Bucket(store)

    client = S3Client()
    assert client.pull("s3://bucket/default/run/report_v0.2.yaml", str(tmp_path)) == 1
    assert (tmp_path / "report_v0.2.yaml").read_text() == "report"


@patch("boto3.resource")
def test_s3_client_pull_folders(mock_resource, tmp_path):
    store = {
        "default/run/": b"",
        "default/run/logs/": b"",
        "default/run/logs/harness.log": b"log",
    }
    mock_resource.return_value.Bucket.return_value = FakeS3Bucket(store)

    assert S3Client().pull("s3://bucket/default/run", str(tmp_path)) == 1
    assert (tmp_path / "logs" / "harness.log").read_text() == "log"


@pytest.mark.parametrize("remote_uri", REMOTE_URIS)
def test_cli_results_push(remote_uri, monkeypatch):
    monkeypatch.setattr(ConfigManager, "get_remote", lambda self, name: remote_uri)
    args = argparse.Namespace(
        results_command="push", remote="prod", path=None, group="default"
    )
    logger = DummyLogger()

    mock_client = MagicMock()
    mock_client.exists.return_value = False
    mock_client.push.return_value = "gs://dest"

    with patch(
        "llmdbenchmark.results_store.commands.push.get_storage_client",
        return_value=mock_client,
    ):
        with patch(
            "llmdbenchmark.results_store.store.StoreManager.find_store_root",
            return_value=Path("/tmp"),
        ):
            with patch(
                "llmdbenchmark.results_store.workspace.WorkspaceManager.list_staged",
                return_value=[
                    {"status": "staged", "path": "/tmp/dummy", "run_uid": "123"}
                ],
            ):
                with patch(
                    "llmdbenchmark.results_store.workspace.WorkspaceManager.remove_workspace"
                ):
                    results.execute(args, logger)

    pushed_uri = mock_client.push.call_args.args[0]
    assert pushed_uri == f"{remote_uri}/default/missing/missing/missing/123"


@patch(
    "llmdbenchmark.results_store.store.StoreManager.find_store_root",
    return_value=Path("/tmp"),
)
def test_cli_results_pull(mock_root):
    args = argparse.Namespace(
        results_command="pull", remote="prod", run_uid="123", dest="/tmp/dest"
    )
    logger = DummyLogger()

    mock_client = MagicMock()
    mock_client.ls.return_value = [
        "default/scenario/model/hardware/123/report_v0.2.yaml"
    ]
    mock_client.pull.return_value = ("/tmp/dest/123", 1)

    with patch(
        "llmdbenchmark.results_store.commands.pull.get_storage_client",
        return_value=mock_client,
    ):
        results.execute(args, logger)


@pytest.mark.parametrize("remote_uri", REMOTE_URIS)
@patch(
    "llmdbenchmark.results_store.store.StoreManager.find_store_root",
    return_value=Path("/tmp"),
)
def test_cli_results_pull_prefix(mock_root, remote_uri, monkeypatch):
    monkeypatch.setattr(ConfigManager, "get_remote", lambda self, name: remote_uri)
    args = argparse.Namespace(
        results_command="pull", remote="prod", run_uid="123", dest="/tmp/dest"
    )
    logger = DummyLogger()

    mock_client = MagicMock()
    mock_client.ls.return_value = [
        "team/default/scenario/model/hardware/123/report_v0.2.yaml"
    ]
    mock_client.pull.return_value = 1

    with patch(
        "llmdbenchmark.results_store.commands.pull.get_storage_client",
        return_value=mock_client,
    ):
        with patch("sys.stdout.isatty", return_value=False):
            results.execute(args, logger)

    pulled_uri, pulled_dest = mock_client.pull.call_args.args
    assert pulled_uri == f"{remote_uri}/default/scenario/model/hardware/123"
    # The workspace is named after the group, which is "default" and not "team".
    assert "prod_default_123" in pulled_dest


@pytest.mark.parametrize("remote_uri", REMOTE_URIS)
def test_cli_results_ls(remote_uri, monkeypatch, capsys):
    monkeypatch.setattr(ConfigManager, "get_remote", lambda self, name: remote_uri)
    args = argparse.Namespace(
        results_command="ls", remote="prod", model=None, hardware=None
    )

    mock_client = MagicMock()
    mock_client.ls.return_value = [
        "team/default/scenario/model/hardware/123/report_v0.2.yaml"
    ]

    with patch(
        "llmdbenchmark.results_store.commands.ls.get_storage_client",
        return_value=mock_client,
    ):
        results.execute(args, DummyLogger())

    output = capsys.readouterr().out
    assert "[default]" in output
    assert "[team]" not in output


@pytest.mark.parametrize("remote_uri", REMOTE_URIS)
def test_cli_push_already_exists_abort(remote_uri, monkeypatch):
    monkeypatch.setattr(ConfigManager, "get_remote", lambda self, name: remote_uri)
    args = argparse.Namespace(
        results_command="push", remote="prod", path=None, group="default"
    )
    logger = DummyLogger()

    mock_client = MagicMock()
    mock_client.exists.return_value = True

    with patch(
        "llmdbenchmark.results_store.commands.push.get_storage_client",
        return_value=mock_client,
    ):
        with patch("sys.stdout.isatty", return_value=False):
            with patch(
                "llmdbenchmark.results_store.store.StoreManager.find_store_root",
                return_value=Path("/tmp"),
            ):
                with patch(
                    "llmdbenchmark.results_store.workspace.WorkspaceManager.list_staged",
                    return_value=[
                        {"status": "staged", "path": "/tmp/dummy", "run_uid": "123"}
                    ],
                ):
                    with pytest.raises(SystemExit):
                        results.execute(args, logger)


def test_cli_add_not_found():
    args = argparse.Namespace(results_command="add", paths=["nonexistent_uid_1234"])
    logger = DummyLogger()

    with patch(
        "llmdbenchmark.results_store.store.StoreManager.find_store_root",
        return_value=Path("/tmp"),
    ):
        with patch("pathlib.Path.exists", return_value=False):
            results.execute(args, logger)


def test_cli_init_fail():
    args = argparse.Namespace(results_command="init")
    logger = DummyLogger()

    with patch(
        "llmdbenchmark.results_store.store.StoreManager.init_store",
        side_effect=Exception("Disk Full"),
    ):
        with pytest.raises(SystemExit):
            results.execute(args, logger)
