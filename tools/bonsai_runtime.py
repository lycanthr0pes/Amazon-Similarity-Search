"""Start and stop an owned loopback llama-server with a bounded readiness wait."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
import errno
import http.client
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import time

from src.search_v2.bonsai_http import RequestsBonsaiTransport as RequestsBonsaiTransport


BONSAI_HOST = "127.0.0.1"
BONSAI_CONTEXT_SIZE = 8192
BONSAI_PARALLEL_SLOTS = 1
BONSAI_STARTUP_DEADLINE_SECONDS = 180
BONSAI_STOP_DEADLINE_SECONDS = 5
BONSAI_HEALTH_POLL_SECONDS = 0.25
BONSAI_HEALTH_TIMEOUT_SECONDS = 1
BONSAI_MIN_PORT = 1024
BONSAI_MAX_PORT = 65535

_CONFIGURATION_ERROR = "Bonsai E2E configuration is invalid"
_PORT_IN_USE_ERROR = "Bonsai E2E loopback port is already in use"
_STARTUP_ERROR = "Bonsai E2E server did not become ready"
_CLEANUP_ERROR = "Bonsai E2E server cleanup failed"


class BonsaiRuntimeError(RuntimeError):
    pass


class BonsaiPortBusyError(BonsaiRuntimeError):
    """A listener or another managed startup already owns the selected port."""


def _raise_configuration_error() -> None:
    raise BonsaiRuntimeError(_CONFIGURATION_ERROR)


def _validated_regular_file(path: object, *, executable: bool) -> Path:
    if not isinstance(path, Path) or not path.is_absolute():
        _raise_configuration_error()
    try:
        details = path.lstat()
    except OSError:
        _raise_configuration_error()
    if not stat.S_ISREG(details.st_mode) or details.st_size <= 0:
        _raise_configuration_error()
    if executable and not os.access(path, os.X_OK):
        _raise_configuration_error()
    return path


@dataclass(frozen=True, slots=True)
class BonsaiConfig:
    server_binary: Path
    model_path: Path
    port: int
    device: str | None = None
    device_name: str | None = None
    vulkan_driver: Path | None = None
    library_paths: tuple[Path, ...] = ()

    def __post_init__(self) -> None:
        _validated_regular_file(self.server_binary, executable=True)
        _validated_regular_file(self.model_path, executable=False)
        if type(self.port) is not int or self.port < BONSAI_MIN_PORT or self.port > BONSAI_MAX_PORT:
            _raise_configuration_error()
        if type(self.library_paths) is not tuple or len(self.library_paths) > 5:
            _raise_configuration_error()
        for path in self.library_paths:
            if not isinstance(path, Path) or not path.is_absolute() or not path.is_dir():
                _raise_configuration_error()
            if ":" in str(path):
                _raise_configuration_error()
        if self.device is None:
            if self.device_name is not None or self.vulkan_driver is not None:
                _raise_configuration_error()
        else:
            if type(self.device) is not str or not re.fullmatch(r"Vulkan[0-9]+", self.device):
                _raise_configuration_error()
            if (
                type(self.device_name) is not str
                or not 1 <= len(self.device_name) <= 200
                or "intel" not in self.device_name.lower()
                or any(s in self.device_name.lower() for s in ("llvmpipe", "software", "\n"))
            ):
                _raise_configuration_error()
            _validated_regular_file(self.vulkan_driver, executable=False)


def build_llama_server_command(config: BonsaiConfig) -> tuple[str, ...]:
    if type(config) is not BonsaiConfig:
        _raise_configuration_error()
    command = (
        str(config.server_binary),
        "-m",
        str(config.model_path),
        "-c",
        str(BONSAI_CONTEXT_SIZE),
        "-np",
        str(BONSAI_PARALLEL_SLOTS),
        "--cache-prompt",
        "--host",
        BONSAI_HOST,
        "--port",
        str(config.port),
        "--log-disable",
    )
    if config.device is not None:
        command += ("--device", config.device, "--n-gpu-layers", "99", "--fit", "off")
    return command


def server_environment(config: BonsaiConfig) -> dict[str, str]:
    env = {"LC_ALL": "C"}
    if config.library_paths:
        env["LD_LIBRARY_PATH"] = ":".join(str(p) for p in config.library_paths)
    if config.device is not None:
        env["VK_DRIVER_FILES"] = str(config.vulkan_driver)
        env["GGML_VK_DISABLE_F16"] = "1"
        # WSL's D3D12 bridge stalled while using asynchronous Vulkan transfers.
        env["GGML_VK_DISABLE_ASYNC"] = "1"
    return env


def _verify_gpu(config: BonsaiConfig) -> None:
    if config.device is None:
        return
    error = "Bonsai configured GPU is unavailable"
    try:
        result = subprocess.run(
            (str(config.server_binary), "--list-devices"),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=server_environment(config),
            timeout=30,
            check=False,
        )
        if result.returncode != 0 or len(result.stdout) > 65_536:
            raise BonsaiRuntimeError(error)
        expected = f"{config.device}: {config.device_name} ("
        if not any(
            line.strip().startswith(expected) for line in result.stdout.decode().splitlines()
        ):
            raise BonsaiRuntimeError(error)
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        raise BonsaiRuntimeError(error) from None


def _port_is_listening(port: int) -> bool:
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        client.settimeout(0.2)
        return client.connect_ex((BONSAI_HOST, port)) == 0
    finally:
        client.close()


def _health_ready(port: int) -> bool:
    connection = http.client.HTTPConnection(
        BONSAI_HOST,
        port,
        timeout=BONSAI_HEALTH_TIMEOUT_SECONDS,
    )
    try:
        connection.request(
            "GET",
            "/health",
            headers={"Accept": "application/json", "Connection": "close"},
        )
        response = connection.getresponse()
        response.read(4096)
        return response.status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def _wait_until_ready(process: subprocess.Popen[bytes], port: int) -> None:
    deadline = time.monotonic() + BONSAI_STARTUP_DEADLINE_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise BonsaiRuntimeError(_STARTUP_ERROR)
        if _health_ready(port):
            return
        time.sleep(BONSAI_HEALTH_POLL_SECONDS)
    raise BonsaiRuntimeError(_STARTUP_ERROR)


def _stop_server(process: subprocess.Popen[bytes], port: int) -> None:
    try:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=BONSAI_STOP_DEADLINE_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                try:
                    process.wait(timeout=BONSAI_STOP_DEADLINE_SECONDS)
                except subprocess.TimeoutExpired:
                    raise BonsaiRuntimeError(_CLEANUP_ERROR) from None
    except (OSError, subprocess.SubprocessError):
        raise BonsaiRuntimeError(_CLEANUP_ERROR) from None

    deadline = time.monotonic() + BONSAI_STOP_DEADLINE_SECONDS
    while time.monotonic() < deadline:
        if not _port_is_listening(port):
            return
        time.sleep(BONSAI_HEALTH_POLL_SECONDS)
    raise BonsaiRuntimeError(_CLEANUP_ERROR)


def _launch_server(config: BonsaiConfig) -> subprocess.Popen[bytes]:
    with ExitStack() as cleanup:
        command = build_llama_server_command(config)
        options = {}
        if sys.platform == "linux":
            lease = cleanup.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
            try:
                lease.bind(f"\0amazon-explorer.bonsai.{os.getuid()}.{config.port}")
            except OSError as error:
                if error.errno == errno.EADDRINUSE:
                    raise BonsaiPortBusyError(_PORT_IN_USE_ERROR) from None
                raise BonsaiRuntimeError(_STARTUP_ERROR) from None
            options["pass_fds"] = (lease.fileno(),)
            command = (
                sys.executable,
                "-I",
                "-S",
                str(Path(__file__).with_name("bonsai_child.py").resolve()),
                str(os.getpid()),
                str(lease.fileno()),
                *command,
            )
        if _port_is_listening(config.port):
            raise BonsaiPortBusyError(_PORT_IN_USE_ERROR)
        _verify_gpu(config)
        try:
            return subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=server_environment(config),
                close_fds=True,
                start_new_session=True,
                **options,
            )
        except OSError:
            raise BonsaiRuntimeError(_STARTUP_ERROR) from None
