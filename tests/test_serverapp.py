import asyncio
import errno
import getpass
import json
import logging
import os
import pathlib
import sys
import types
import warnings
from unittest.mock import MagicMock, patch

import pytest
from jupyter_core.application import NoStart
from tornado import web
from traitlets import TraitError
from traitlets.config import Config
from traitlets.tests.utils import check_help_all_output

from jupyter_server.auth.decorator import allow_unauthenticated, authorized
from jupyter_server.auth.security import passwd_check
from jupyter_server.serverapp import (
    JupyterPasswordApp,
    JupyterServerListApp,
    ServerApp,
    ServerWebApplication,
    _has_tornado_web_authenticated,
    list_running_servers,
    random_ports,
)
from jupyter_server.services.contents.filemanager import (
    AsyncFileContentsManager,
    FileContentsManager,
)
from jupyter_server.utils import pathname2url, urljoin


@pytest.fixture(params=[FileContentsManager, AsyncFileContentsManager])
def jp_file_contents_manager_class(request, tmp_path):
    return request.param


def test_help_output():
    """jupyter server --help-all works"""
    check_help_all_output("jupyter_server")


@pytest.mark.parametrize(
    "format",
    [
        "json",
        "jsonlist",
        "",
    ],
)
def test_server_list(jp_configurable_serverapp, capsys, format):
    app = jp_configurable_serverapp(log=logging.getLogger())

    app.write_server_info_file()

    capsys.readouterr()
    listapp = JupyterServerListApp(
        parent=app,
    )
    if format:
        setattr(listapp, format, True)
    listapp.start()
    captured = capsys.readouterr()
    sys.stdout.write(captured.out)
    sys.stderr.write(captured.err)
    out = captured.out.strip()

    if not format:
        assert "Currently running servers:" in out
        assert app.connection_url in out
        assert len(out.splitlines()) == 2
        return

    if format == "jsonlist":
        servers = json.loads(out)
    elif format == "json":
        servers = [json.loads(line) for line in out.splitlines()]
    assert len(servers) == 1
    sinfo = servers[0]

    assert sinfo["port"] == app.port
    assert sinfo["url"] == app.connection_url
    assert sinfo["version"] == app.version


def test_server_info_file(tmp_path, jp_configurable_serverapp):
    app = jp_configurable_serverapp(log=logging.getLogger())

    app.write_server_info_file()
    servers = list(list_running_servers(app.runtime_dir))

    assert len(servers) == 1
    sinfo = servers[0]

    assert sinfo["port"] == app.port
    assert sinfo["url"] == app.connection_url
    assert sinfo["version"] == app.version

    app.remove_server_info_file()

    assert list(list_running_servers(app.runtime_dir)) == []
    app.remove_server_info_file()


def test_root_dir(tmp_path, jp_configurable_serverapp):
    app = jp_configurable_serverapp(root_dir=str(tmp_path))
    assert app.root_dir == str(tmp_path)


# Build a list of invalid paths
@pytest.fixture(params=[("notebooks",), ("root", "dir", "is", "missing"), ("test.txt",)])
def invalid_root_dir(tmp_path, request):
    path = tmp_path.joinpath(*request.param)
    # If the path is a file, create it.
    if os.path.splitext(str(path))[1] != "":
        path.write_text("")
    return str(path)


def test_invalid_root_dir(invalid_root_dir, jp_configurable_serverapp):
    app = jp_configurable_serverapp()
    with pytest.raises(TraitError):
        app.root_dir = invalid_root_dir


@pytest.fixture(params=[("/",), ("first-level",), ("first-level", "second-level")])
def valid_root_dir(tmp_path, request):
    path = tmp_path.joinpath(*request.param)
    if not path.exists():
        # Create path in temporary directory
        path.mkdir(parents=True)
    return str(path)


def test_valid_root_dir(valid_root_dir, jp_configurable_serverapp):
    app = jp_configurable_serverapp(root_dir=valid_root_dir)
    root_dir = valid_root_dir
    # If nested path, the last slash should
    # be stripped by the root_dir trait.
    if root_dir != "/":
        root_dir = valid_root_dir.rstrip("/")
    assert app.root_dir == root_dir


async def test_generate_config(tmp_path, jp_configurable_serverapp):
    app = jp_configurable_serverapp(config_dir=str(tmp_path))
    app.initialize(["--generate-config", "--allow-root"])
    with pytest.raises(NoStart):
        app.start()
    assert tmp_path.joinpath("jupyter_server_config.py").exists()


def test_server_password(tmp_path, jp_configurable_serverapp):
    password = "secret"
    with (
        patch.dict("os.environ", {"JUPYTER_CONFIG_DIR": str(tmp_path)}),
        patch.object(getpass, "getpass", return_value=password),
    ):
        app = JupyterPasswordApp(log_level=logging.ERROR)
        app.initialize([])
        app.start()
        sv = jp_configurable_serverapp()
        sv.load_config_file()
        assert sv.identity_provider.hashed_password != ""
        passwd_check(sv.identity_provider.hashed_password, password)


@pytest.mark.parametrize(
    "env,expected",
    [
        ["yes", True],
        ["Yes", True],
        ["True", True],
        ["true", True],
        ["TRUE", True],
        ["no", False],
        ["nooo", False],
        ["FALSE", False],
        ["false", False],
    ],
)
def test_allow_unauthenticated_env_var(jp_configurable_serverapp, env, expected):
    with patch.dict("os.environ", {"JUPYTER_SERVER_ALLOW_UNAUTHENTICATED_ACCESS": env}):
        app = jp_configurable_serverapp()
        assert app.allow_unauthenticated_access == expected


def test_list_running_servers(jp_serverapp, jp_web_app):
    servers = list(list_running_servers(jp_serverapp.runtime_dir))
    assert len(servers) >= 1


@pytest.fixture
def prefix_path(jp_root_dir, tmp_path):
    """If a given path is prefixed with the literal
    strings `/jp_root_dir` or `/tmp_path`, replace those
    strings with these fixtures.

    Returns a pathlib Path object.
    """

    def _inner(rawpath):
        path = pathlib.PurePosixPath(rawpath)
        if rawpath.startswith("/jp_root_dir"):
            path = jp_root_dir.joinpath(*path.parts[2:])
        elif rawpath.startswith("/tmp_path"):
            path = tmp_path.joinpath(*path.parts[2:])
        return pathlib.Path(path)

    return _inner


@pytest.mark.parametrize(
    "root_dir,file_to_run,expected_output",
    [
        (None, "notebook.ipynb", "notebook.ipynb"),
        (None, "/tmp_path/path/to/notebook.ipynb", "notebook.ipynb"),
        ("/jp_root_dir", "/tmp_path/path/to/notebook.ipynb", SystemExit),
        ("/tmp_path", "/tmp_path/path/to/notebook.ipynb", "path/to/notebook.ipynb"),
        ("/jp_root_dir", "notebook.ipynb", "notebook.ipynb"),
        ("/jp_root_dir", "path/to/notebook.ipynb", "path/to/notebook.ipynb"),
    ],
)
def test_resolve_file_to_run_and_root_dir(prefix_path, root_dir, file_to_run, expected_output):
    # Verify that the Singleton instance is cleared before the test runs.
    ServerApp.clear_instance()

    # Setup the file_to_run path, in case the server checks
    # if the directory exists before initializing the server.
    file_to_run = prefix_path(file_to_run)
    if file_to_run.is_absolute():
        file_to_run.parent.mkdir(parents=True, exist_ok=True)
    kwargs = {"file_to_run": str(file_to_run)}

    # Setup the root_dir path, in case the server checks
    # if the directory exists before initializing the server.
    if root_dir:
        root_dir = prefix_path(root_dir)
        if root_dir.is_absolute():
            root_dir.parent.mkdir(parents=True, exist_ok=True)
        kwargs["root_dir"] = str(root_dir)

    # Create the notebook in the given location
    serverapp = ServerApp.instance(**kwargs)

    if expected_output is SystemExit:
        with pytest.raises(SystemExit):
            serverapp._resolve_file_to_run_and_root_dir()
    else:
        relpath = serverapp._resolve_file_to_run_and_root_dir()
        assert relpath == str(pathlib.Path(expected_output))

    # Clear the singleton instance after each run.
    ServerApp.clear_instance()


# Test the URLs returned by ServerApp. The `<generated>` piece
# in urls shown below will be replaced with the token
# generated by the ServerApp on instance creation.
@pytest.mark.parametrize(
    "config,public_url,local_url,connection_url",
    [
        # Token is hidden when configured.
        (
            {"token": "test"},
            "http://localhost:8888/?token=...",
            "http://127.0.0.1:8888/?token=...",
            "http://localhost:8888/",
        ),
        # Verify port number has changed
        (
            {"port": 9999},
            "http://localhost:9999/?token=<generated>",
            "http://127.0.0.1:9999/?token=<generated>",
            "http://localhost:9999/",
        ),
        (
            {"ip": "1.1.1.1"},
            "http://1.1.1.1:8888/?token=<generated>",
            "http://127.0.0.1:8888/?token=<generated>",
            "http://1.1.1.1:8888/",
        ),
        # Verify that HTTPS is returned when certfile is given
        (
            {"certfile": "/path/to/dummy/file"},
            "https://localhost:8888/?token=<generated>",
            "https://127.0.0.1:8888/?token=<generated>",
            "https://localhost:8888/",
        ),
        # Verify changed port and a custom display URL
        (
            {"port": 9999, "custom_display_url": "http://test.org"},
            "http://test.org/?token=<generated>",
            "http://127.0.0.1:9999/?token=<generated>",
            "http://localhost:9999/",
        ),
        (
            {"base_url": "/", "default_url": "/test/"},
            "http://localhost:8888/test/?token=<generated>",
            "http://127.0.0.1:8888/test/?token=<generated>",
            "http://localhost:8888/",
        ),
        # Verify unix socket URLs are handled properly
        (
            {"sock": "/tmp/jp-test.sock"},
            "http+unix://%2Ftmp%2Fjp-test.sock/?token=<generated>",
            "http+unix://%2Ftmp%2Fjp-test.sock/?token=<generated>",
            "http+unix://%2Ftmp%2Fjp-test.sock/",
        ),
        (
            {"base_url": "/", "default_url": "/test/", "sock": "/tmp/jp-test.sock"},
            "http+unix://%2Ftmp%2Fjp-test.sock/test/?token=<generated>",
            "http+unix://%2Ftmp%2Fjp-test.sock/test/?token=<generated>",
            "http+unix://%2Ftmp%2Fjp-test.sock/",
        ),
        (
            # https://github.com/jupyter-server/jupyter_server/issues/743
            {"ip": ""},
            "http://localhost:8888/?token=<generated>",
            "http://127.0.0.1:8888/?token=<generated>",
            "http://localhost:8888/",
        ),
        (
            # https://github.com/jupyterlab/jupyterlab/issues/15520
            {"ip": "0.0.0.0"},
            "http://0.0.0.0:8888/?token=<generated>",
            "http://127.0.0.1:8888/?token=<generated>",
            "http://myhost:8888/",
        ),
        (
            # https://github.com/jupyterlab/jupyterlab/issues/15520
            {"ip": "::"},
            "http://[::]:8888/?token=<generated>",
            "http://[::1]:8888/?token=<generated>",
            "http://myhost:8888/",
        ),
    ],
)
def test_urls(config, public_url, local_url, connection_url):
    # Verify we're working with a clean instance.
    ServerApp.clear_instance()
    serverapp = ServerApp.instance(**config)
    serverapp.init_configurables()
    token = serverapp.identity_provider.token
    # If a token is generated (not set by config), update
    # expected_url with token.
    if serverapp.identity_provider.token_generated:
        public_url = public_url.replace("<generated>", token)
        local_url = local_url.replace("<generated>", token)
        connection_url = connection_url.replace("<generated>", token)
    assert serverapp.public_url == public_url
    assert serverapp.local_url == local_url
    with patch("socket.gethostname", return_value="myhost"):
        assert serverapp.connection_url == connection_url
    # Cleanup singleton after test.
    ServerApp.clear_instance()


@pytest.mark.parametrize(
    "config,connect_url",
    [
        # Non-wildcard addresses: mirrors display_url.
        (
            {"ip": ""},
            "http://localhost:8888/?token=<generated>\n    http://127.0.0.1:8888/?token=<generated>",
        ),
        (
            {"ip": "127.0.0.1"},
            "http://127.0.0.1:8888/?token=<generated>",
        ),
        # Sockets: mirrors display_url.
        (
            {"sock": "/tmp/jp-test.sock"},
            "http+unix://%2Ftmp%2Fjp-test.sock/?token=<generated>",
        ),
        # Wildcard addresses are not connectable: use the machine's
        # hostname instead, with a trailing note that any address works.
        (
            {"ip": "0.0.0.0"},
            "http://myhost:8888/?token=<generated>\n"
            "    http://127.0.0.1:8888/?token=<generated>\n"
            "The server is listening on all interfaces, "
            "so any hostname or IP of this machine will work.",
        ),
        # Wildcard but ipv6
        (
            {"ip": "::"},
            "http://myhost:8888/?token=<generated>\n"
            "    http://[::1]:8888/?token=<generated>\n"
            "The server is listening on all interfaces, "
            "so any hostname or IP of this machine will work.",
        ),
    ],
)
def test_connect_url(config, connect_url):
    # Verify we're working with a clean instance.
    ServerApp.clear_instance()
    serverapp = ServerApp.instance(**config)
    serverapp.init_configurables()
    token = serverapp.identity_provider.token
    if serverapp.identity_provider.token_generated:
        connect_url = connect_url.replace("<generated>", token)

    with patch("socket.gethostname", return_value="myhost"):
        assert serverapp.connect_url == connect_url

    # The wildcard address is never advertised as connectable.
    assert "0.0.0.0" not in serverapp.connect_url
    assert "[::]" not in serverapp.connect_url
    # Cleanup singleton after test.
    ServerApp.clear_instance()


def test_password_auth_logs_connect_url_for_wildcard():
    config = Config()
    config.PasswordIdentityProvider.hashed_password = "configured-password-hash"
    app = ServerApp(
        ip="0.0.0.0",
        port=8889,
        allow_root=True,
        open_browser=False,
        no_browser_open_file=True,
        config=config,
    )
    app.init_configurables()
    assert not app.identity_provider.token

    with (
        patch("socket.gethostname", return_value="myhost"),
        patch.object(app, "write_server_info_file"),
        patch.object(app.log, "critical") as log_critical,
    ):
        app.start_app()

    assert any(f"http://myhost:{app.port}/" in call.args[0] for call in log_critical.call_args_list)


# Preferred dir tests
# ----------------------------------------------------------------------------
@pytest.mark.filterwarnings("ignore::FutureWarning")
def test_valid_preferred_dir(tmp_path, jp_configurable_serverapp):
    path = str(tmp_path)
    app = jp_configurable_serverapp(root_dir=path, preferred_dir=path)
    assert app.root_dir == path
    assert app.preferred_dir == path
    assert app.root_dir == app.preferred_dir
    assert app.contents_manager.root_dir == path
    assert app.contents_manager.preferred_dir == ""


@pytest.mark.filterwarnings("ignore::FutureWarning")
def test_valid_preferred_dir_is_root_subdir(tmp_path, jp_configurable_serverapp):
    path = str(tmp_path)
    path_subdir = str(tmp_path / "subdir")
    os.makedirs(path_subdir, exist_ok=True)
    app = jp_configurable_serverapp(root_dir=path, preferred_dir=path_subdir)
    assert app.root_dir == path
    assert app.preferred_dir == path_subdir
    assert app.preferred_dir.startswith(app.root_dir)
    assert app.contents_manager.preferred_dir == "subdir"


def test_valid_preferred_dir_does_not_exist(tmp_path, jp_configurable_serverapp):
    path = str(tmp_path)
    path_subdir = str(tmp_path / "subdir")
    with pytest.raises(TraitError) as error:
        jp_configurable_serverapp(root_dir=path, preferred_dir=path_subdir)

    assert "No such preferred dir:" in str(error)


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_preferred_dir_validation_sync_regression(
    tmp_path, jp_configurable_serverapp, jp_file_contents_manager_class
):
    path = str(tmp_path)
    path_subdir = str(tmp_path / "subdir")
    os.makedirs(path_subdir, exist_ok=True)
    app = jp_configurable_serverapp(
        root_dir=path,
        contents_manager_class=jp_file_contents_manager_class,
    )
    app.contents_manager.preferred_dir = path_subdir
    assert app.preferred_dir == path_subdir
    assert app.preferred_dir.startswith(app.root_dir)
    assert app.contents_manager.preferred_dir == "subdir"


# This tests some deprecated behavior as well
@pytest.mark.filterwarnings("ignore::FutureWarning")
@pytest.mark.parametrize(
    "root_dir_loc,preferred_dir_loc,config_target",
    [
        ("cli", "cli", "ServerApp"),
        ("cli", "cli", "FileContentsManager"),
        ("cli", "config", "ServerApp"),
        ("cli", "config", "FileContentsManager"),
        ("cli", "default", "ServerApp"),
        ("cli", "default", "FileContentsManager"),
        ("config", "cli", "ServerApp"),
        ("config", "cli", "FileContentsManager"),
        ("config", "config", "ServerApp"),
        ("config", "config", "FileContentsManager"),
        ("config", "default", "ServerApp"),
        ("config", "default", "FileContentsManager"),
        ("default", "cli", "ServerApp"),
        ("default", "cli", "FileContentsManager"),
        ("default", "config", "ServerApp"),
        ("default", "config", "FileContentsManager"),
        ("default", "default", "ServerApp"),
        ("default", "default", "FileContentsManager"),
    ],
)
def test_preferred_dir_validation(
    root_dir_loc,
    preferred_dir_loc,
    config_target,
    tmp_path,
    jp_config_dir,
    jp_configurable_serverapp,
):
    expected_root_dir = str(tmp_path)

    os_preferred_dir = str(tmp_path / "subdir")
    os.makedirs(os_preferred_dir, exist_ok=True)
    config_preferred_dir = os_preferred_dir if config_target == "ServerApp" else "subdir"
    config_preferred_dir = config_preferred_dir + "/"  # add trailing slash to ensure it is removed
    expected_preferred_dir = "subdir"

    argv = []
    kwargs = {"root_dir": None}

    config_lines = []
    config_file = None
    if root_dir_loc == "config" or preferred_dir_loc == "config":
        config_file = jp_config_dir.joinpath("jupyter_server_config.py")

    if root_dir_loc == "cli":
        argv.append(f"--{config_target}.root_dir={expected_root_dir}")
    if root_dir_loc == "config":
        config_lines.append(f'c.{config_target}.root_dir = r"{expected_root_dir}"')
    if root_dir_loc == "default":
        expected_root_dir = os.getcwd()

    if preferred_dir_loc == "cli":
        argv.append(f"--{config_target}.preferred_dir={config_preferred_dir}")
    if preferred_dir_loc == "config":
        config_lines.append(f'c.{config_target}.preferred_dir = r"{config_preferred_dir}"')
    if preferred_dir_loc == "default":
        expected_preferred_dir = ""

    if config_file is not None:
        config_file.write_text("\n".join(config_lines))

    if argv:
        kwargs["argv"] = argv  # type:ignore[assignment]

    if root_dir_loc == "default" and preferred_dir_loc != "default":  # error expected
        with pytest.raises(SystemExit):
            jp_configurable_serverapp(**kwargs)
    else:
        app = jp_configurable_serverapp(**kwargs)
        assert app.contents_manager.root_dir == expected_root_dir
        assert app.contents_manager.preferred_dir == expected_preferred_dir
        assert ".." not in expected_preferred_dir


def test_invalid_preferred_dir_does_not_exist(tmp_path, jp_configurable_serverapp):
    path = str(tmp_path)
    path_subdir = str(tmp_path / "subdir")
    with pytest.raises(TraitError) as error:
        app = jp_configurable_serverapp(root_dir=path, preferred_dir=path_subdir)

    assert "No such preferred dir:" in str(error)


def test_invalid_preferred_dir_does_not_exist_set(tmp_path, jp_configurable_serverapp):
    path = str(tmp_path)
    path_subdir = str(tmp_path / "subdir")

    app = jp_configurable_serverapp(root_dir=path)
    with pytest.raises(TraitError) as error:
        app.preferred_dir = path_subdir

    assert "No such preferred dir:" in str(error)


@pytest.mark.filterwarnings("ignore::FutureWarning")
def test_invalid_preferred_dir_not_root_subdir(tmp_path, jp_configurable_serverapp):
    path = str(tmp_path / "subdir")
    os.makedirs(path, exist_ok=True)
    not_subdir_path = str(tmp_path)

    with pytest.raises(SystemExit):
        jp_configurable_serverapp(root_dir=path, preferred_dir=not_subdir_path)


async def test_invalid_preferred_dir_not_root_subdir_set(tmp_path, jp_configurable_serverapp):
    path = str(tmp_path / "subdir")
    os.makedirs(path, exist_ok=True)
    not_subdir_path = os.path.relpath(tmp_path, path)

    app = jp_configurable_serverapp(root_dir=path)
    with pytest.raises(TraitError) as error:
        app.contents_manager.preferred_dir = not_subdir_path

    assert "is outside root contents directory" in str(error.value)


async def test_absolute_preferred_dir_not_root_subdir_set(tmp_path, jp_configurable_serverapp):
    path = str(tmp_path / "subdir")
    os.makedirs(path, exist_ok=True)
    not_subdir_path = str(tmp_path)

    app = jp_configurable_serverapp(root_dir=path)

    with pytest.raises(TraitError) as error:
        app.contents_manager.preferred_dir = not_subdir_path

    if os.name == "nt":
        assert "is not a relative API path" in str(error.value)
    else:
        assert "Preferred directory not found" in str(error.value)


def test_random_ports():
    ports = list(random_ports(500, 50))
    assert len(ports) == 50


def test_server_web_application(jp_serverapp):
    server: ServerApp = jp_serverapp
    server.default_url = "/foo"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        app = ServerWebApplication(
            server,
            [],
            server.kernel_manager,
            server.contents_manager,
            server.session_manager,
            server.kernel_manager,
            server.config_manager,
            server.event_logger,
            [],
            server.log,
            server.base_url,
            server.default_url,
            {},
            {},
        )
    app.init_handlers([], app.settings)


def test_misc(jp_serverapp, tmp_path):
    app: ServerApp = jp_serverapp
    assert app.terminals_enabled is True
    app.extra_args = [str(tmp_path)]
    app.parse_command_line([])


def test_deprecated_props(jp_serverapp, tmp_path):
    app: ServerApp = jp_serverapp
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        app.cookie_options = dict(foo=1)
        app.get_secure_cookie_kwargs = dict(bar=1)
        app.notebook_dir = str(tmp_path)
        app.server_extensions = dict(foo=True)
        app.kernel_ws_protocol = "foo"
        app.limit_rate = True
        app.iopub_msg_rate_limit = 10
        app.iopub_data_rate_limit = 10
        app.rate_limit_window = 10
    with pytest.raises(SystemExit):
        app.pylab = "foo"


def test_signals(jp_serverapp):
    app: ServerApp = jp_serverapp
    app.answer_yes = True
    app._restore_sigint_handler()
    app._handle_sigint(None, None)
    app._confirm_exit()
    app._signal_info(None, None)


async def test_shutdown_no_activity(jp_serverapp):
    app: ServerApp = jp_serverapp
    app.extension_manager.extensions = {}
    app.exit = lambda _: None  # type:ignore[assignment,misc]
    app.shutdown_no_activity()
    app.shutdown_no_activity_timeout = 1
    app.init_shutdown_no_activity()


def test_running_server_info(jp_serverapp):
    app: ServerApp = jp_serverapp
    app.running_server_info(True)


@pytest.mark.parametrize("should_exist", [True, False])
async def test_browser_open_files(jp_configurable_serverapp, should_exist, caplog):
    app = jp_configurable_serverapp(no_browser_open_file=not should_exist)
    await app._post_start()
    assert os.path.exists(app.browser_open_file) == should_exist
    url = urljoin("file:", pathname2url(app.browser_open_file))
    url_messages = [rec.message for rec in caplog.records if url in rec.message]
    assert url_messages if should_exist else not url_messages


def test_browser_open_file_uses_hostname_for_wildcard(jp_configurable_serverapp):
    app = jp_configurable_serverapp(ip="0.0.0.0")

    with patch("socket.gethostname", return_value="myhost"):
        app.write_browser_open_file()

    browser_open_file = pathlib.Path(app.browser_open_file).read_text(encoding="utf-8")
    assert "http://myhost:" in browser_open_file
    assert "http://0.0.0.0:" not in browser_open_file


def test_deprecated_notebook_dir_priority(jp_configurable_serverapp, tmp_path):
    notebook_dir = tmp_path / "notebook"
    notebook_dir.mkdir()
    cli_dir = tmp_path / "cli"
    cli_dir.mkdir()

    app = jp_configurable_serverapp(argv=[str(cli_dir)], root_dir=None)
    assert app._root_dir_set

    # simulate delayed loading of notebook_dir config
    # this should _not_ take priority over an explicitly set root_dir
    # as done by notebook_shim
    cfg = Config()
    cfg.ServerApp.notebook_dir = str(notebook_dir)
    app.update_config(cfg)
    assert app.root_dir == str(cli_dir)


def test_immutable_cache_trait():
    # Verify we're working with a clean instance.
    ServerApp.clear_instance()
    kwargs = {"static_immutable_cache": "/test/immutable"}
    serverapp = ServerApp.instance(**kwargs)
    serverapp.init_configurables()
    serverapp.init_webapp()
    assert serverapp.web_app.settings["static_immutable_cache"] == ["/test/immutable"]


def test():
    pass


@pytest.mark.parametrize(
    "method, expected",
    [
        [test, False],
        [allow_unauthenticated(test), False],
        [authorized(test), False],
        [web.authenticated(test), True],
        [web.authenticated(authorized(test)), True],
        [authorized(web.authenticated(test)), False],  # wrong order!
    ],
)
def test_tornado_authentication_detection(method, expected):
    assert _has_tornado_web_authenticated(method) == expected


def test_find_http_port_zero_resolves_real_port(jp_configurable_serverapp):
    """port=0 should resolve to the real OS-assigned port, not stay 0 (#1650)."""
    app = jp_configurable_serverapp()
    app.port = 0
    app._find_http_port()
    assert app.port != 0


def test_bind_http_server_tcp_success(jp_configurable_serverapp):
    """Normal case: listen succeeds, returns True."""
    app = jp_configurable_serverapp()
    mock_server = MagicMock()
    with patch.object(
        type(app), "http_server", new_callable=lambda: property(lambda self: mock_server)
    ):
        assert app._bind_http_server_tcp() is True
        mock_server.listen.assert_called_once_with(app.port, app.ip)


def test_bind_http_server_tcp_eaddrinuse(jp_configurable_serverapp):
    """EADDRINUSE: returns False instead of crashing with a traceback."""
    app = jp_configurable_serverapp()
    mock_server = MagicMock()
    mock_server.listen.side_effect = OSError(errno.EADDRINUSE, "Address already in use")
    with patch.object(
        type(app), "http_server", new_callable=lambda: property(lambda self: mock_server)
    ):
        assert app._bind_http_server_tcp() is False


def test_bind_http_server_tcp_eacces(jp_configurable_serverapp):
    """EACCES: returns False instead of crashing with a traceback."""
    app = jp_configurable_serverapp()
    mock_server = MagicMock()
    mock_server.listen.side_effect = OSError(errno.EACCES, "Permission denied")
    with patch.object(
        type(app), "http_server", new_callable=lambda: property(lambda self: mock_server)
    ):
        assert app._bind_http_server_tcp() is False


def test_bind_http_server_tcp_unexpected_oserror(jp_configurable_serverapp):
    """Unexpected OSError: re-raised, not silently swallowed."""
    app = jp_configurable_serverapp()
    mock_server = MagicMock()
    mock_server.listen.side_effect = OSError(errno.ENOENT, "No such file or directory")
    with patch.object(
        type(app), "http_server", new_callable=lambda: property(lambda self: mock_server)
    ):
        with pytest.raises(OSError, match="No such file or directory"):
            app._bind_http_server_tcp()


def test_bind_http_server_tcp_eaddrinuse_logs_warning(jp_configurable_serverapp, caplog):
    """EADDRINUSE: logs a warning mentioning the port."""
    app = jp_configurable_serverapp()
    mock_server = MagicMock()
    mock_server.listen.side_effect = OSError(errno.EADDRINUSE, "Address already in use")
    with patch.object(
        type(app), "http_server", new_callable=lambda: property(lambda self: mock_server)
    ):
        with caplog.at_level(logging.WARNING):
            app._bind_http_server_tcp()
    assert any("already in use" in rec.message for rec in caplog.records)


def test_bind_http_server_tcp_eacces_logs_warning(jp_configurable_serverapp, caplog):
    """EACCES: logs a warning mentioning permission denied."""
    app = jp_configurable_serverapp()
    mock_server = MagicMock()
    mock_server.listen.side_effect = OSError(errno.EACCES, "Permission denied")
    with patch.object(
        type(app), "http_server", new_callable=lambda: property(lambda self: mock_server)
    ):
        with caplog.at_level(logging.WARNING):
            app._bind_http_server_tcp()
    assert any("denied" in rec.message.lower() for rec in caplog.records)


@pytest.mark.parametrize("trait", ["websocket_ping_interval", "websocket_ping_timeout"])
@pytest.mark.parametrize("value, warns", [(30, False), (30000, True)])
def test_websocket_ping_in_milliseconds_logs_warning(
    jp_configurable_serverapp, caplog, trait, value, warns
):
    app = jp_configurable_serverapp()
    with caplog.at_level(logging.WARNING):
        setattr(app, trait, value)
    assert any(f"ServerApp.{trait} is in seconds" in rec.message for rec in caplog.records) == warns


def test_bind_http_server_eaddrinuse_exits_cleanly(jp_configurable_serverapp):
    """Integration: _bind_http_server calls exit(1) when TCP bind returns False."""
    app = jp_configurable_serverapp()
    mock_server = MagicMock()
    mock_server.listen.side_effect = OSError(errno.EADDRINUSE, "Address already in use")
    with patch.object(
        type(app), "http_server", new_callable=lambda: property(lambda self: mock_server)
    ):
        with patch.object(app, "exit") as mock_exit:
            app._bind_http_server()
            mock_exit.assert_called_once_with(1)


def test_init_asyncio_patch_skips_deprecated_policies_on_python_314():
    """Python >= 3.14 must not import or call deprecated asyncio policy APIs on Windows."""
    fake_asyncio = types.ModuleType("asyncio")

    def fail_getattr(name: str):
        raise AssertionError(f"unexpected asyncio.{name} access on Python 3.14+")

    fake_asyncio.__getattr__ = fail_getattr  # type: ignore[method-assign]

    with (
        patch.object(sys, "platform", "win32"),
        patch.object(sys, "version_info", (3, 14, 0, "final", 0)),
        patch.dict(sys.modules, {"asyncio": fake_asyncio}),
    ):
        ServerApp._init_asyncio_patch()


def test_init_ioloop_sets_selector_loop_on_python_314_without_policy():
    """Python >= 3.14 configures SelectorEventLoop directly when no loop exists."""
    ServerApp.clear_instance()
    created_loops: list[asyncio.AbstractEventLoop] = []
    mock_io_loop = MagicMock()

    def record_set_loop(loop: asyncio.AbstractEventLoop) -> None:
        created_loops.append(loop)

    try:
        app = ServerApp()
        with (
            patch.object(sys, "platform", "win32"),
            patch.object(sys, "version_info", (3, 14, 0, "final", 0)),
            patch(
                "asyncio.get_event_loop_policy",
                side_effect=AssertionError("deprecated get_event_loop_policy called"),
                create=True,
            ),
            patch(
                "asyncio.set_event_loop_policy",
                side_effect=AssertionError("deprecated set_event_loop_policy called"),
                create=True,
            ),
            patch("asyncio.get_running_loop", side_effect=RuntimeError("no running loop")),
            patch("asyncio.get_event_loop", side_effect=RuntimeError("no current loop")),
            patch("asyncio.set_event_loop", side_effect=record_set_loop),
            patch("tornado.ioloop.IOLoop.current", return_value=mock_io_loop),
        ):
            app.init_ioloop()
        assert len(created_loops) == 1
        assert isinstance(created_loops[0], asyncio.SelectorEventLoop)
        assert app.io_loop is mock_io_loop
    finally:
        for loop in created_loops:
            loop.close()
        ServerApp.clear_instance()


def test_init_asyncio_patch_sets_selector_policy_before_python_314():
    """Python < 3.14 still prefers WindowsSelectorEventLoopPolicy when Proactor is active."""
    fake_proactor_cls = type("WindowsProactorEventLoopPolicy", (), {})
    fake_selector_cls = type("WindowsSelectorEventLoopPolicy", (), {})
    fake_proactor = fake_proactor_cls()
    mock_set_policy = MagicMock()

    fake_asyncio = types.ModuleType("asyncio")
    fake_asyncio.WindowsProactorEventLoopPolicy = fake_proactor_cls  # type: ignore[attr-defined]
    fake_asyncio.WindowsSelectorEventLoopPolicy = fake_selector_cls  # type: ignore[attr-defined]
    fake_asyncio.get_event_loop_policy = MagicMock(return_value=fake_proactor)  # type: ignore[attr-defined]
    fake_asyncio.set_event_loop_policy = mock_set_policy  # type: ignore[attr-defined]

    with (
        patch.object(sys, "platform", "win32"),
        patch.object(sys, "version_info", (3, 13, 0, "final", 0)),
        patch.dict(sys.modules, {"asyncio": fake_asyncio}),
    ):
        ServerApp._init_asyncio_patch()
        mock_set_policy.assert_called_once()
        assert isinstance(mock_set_policy.call_args[0][0], fake_selector_cls)


def test_init_ioloop_preserves_existing_loop_on_python_314():
    """Python >= 3.14 preserves an existing running loop in init_ioloop."""
    ServerApp.clear_instance()
    mock_io_loop = MagicMock()
    try:
        app = ServerApp()
        with (
            patch.object(sys, "platform", "win32"),
            patch.object(sys, "version_info", (3, 14, 0, "final", 0)),
            patch("asyncio.get_running_loop", return_value=MagicMock()),
            patch("asyncio.set_event_loop") as mock_set_loop,
            patch("tornado.ioloop.IOLoop.current", return_value=mock_io_loop),
        ):
            app.init_ioloop()
        mock_set_loop.assert_not_called()
        assert app.io_loop is mock_io_loop
    finally:
        ServerApp.clear_instance()


def test_init_ioloop_preserves_open_current_loop_on_python_314():
    """Python >= 3.14 preserves an open non-running current loop in init_ioloop."""
    ServerApp.clear_instance()
    mock_io_loop = MagicMock()
    existing_loop = MagicMock()
    existing_loop.is_closed.return_value = False
    try:
        app = ServerApp()
        with (
            patch.object(sys, "platform", "win32"),
            patch.object(sys, "version_info", (3, 14, 0, "final", 0)),
            patch("asyncio.get_running_loop", side_effect=RuntimeError("no running loop")),
            patch("asyncio.get_event_loop", return_value=existing_loop),
            patch("asyncio.set_event_loop") as mock_set_loop,
            patch("tornado.ioloop.IOLoop.current", return_value=mock_io_loop),
        ):
            app.init_ioloop()
        mock_set_loop.assert_not_called()
        assert app.io_loop is mock_io_loop
    finally:
        ServerApp.clear_instance()


def test_init_ioloop_replaces_closed_loop_on_python_314():
    """Python >= 3.14 replaces a closed current loop with SelectorEventLoop in init_ioloop."""
    ServerApp.clear_instance()
    created_loops: list[asyncio.AbstractEventLoop] = []
    mock_io_loop = MagicMock()
    closed_loop = MagicMock()
    closed_loop.is_closed.return_value = True

    def record_set_loop(loop: asyncio.AbstractEventLoop) -> None:
        created_loops.append(loop)

    try:
        app = ServerApp()
        with (
            patch.object(sys, "platform", "win32"),
            patch.object(sys, "version_info", (3, 14, 0, "final", 0)),
            patch("asyncio.get_running_loop", side_effect=RuntimeError("no running loop")),
            patch("asyncio.get_event_loop", return_value=closed_loop),
            patch("asyncio.set_event_loop", side_effect=record_set_loop),
            patch("tornado.ioloop.IOLoop.current", return_value=mock_io_loop),
        ):
            app.init_ioloop()
        assert len(created_loops) == 1
        assert isinstance(created_loops[0], asyncio.SelectorEventLoop)
        assert app.io_loop is mock_io_loop
    finally:
        for loop in created_loops:
            loop.close()
        ServerApp.clear_instance()
