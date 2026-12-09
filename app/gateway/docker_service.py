"""Docker service for the IBKR Gateway."""

import hashlib
import logging
import os
import time
import asyncio
import docker
import yaml
from pathlib import Path
from datetime import datetime, UTC
from ib_async import IB
from typing import Any
from app.core.setup_logging import logger
from app.core.config import get_config
from app.core.accounts import (
    HOST_LIVE_API_PORT,
    HOST_PAPER_API_PORT,
    remote_desktop_access,
)
from app.core.accounts import get_account_registry
from app.util.terminal import terminal_link

config = get_config()

VNC_PORT_DOCKER = 5900
RDP_PORT_DOCKER = 3389

# Run container on the host network when NAT is broken on this host.
# Default false: container uses the Docker bridge network.
USE_HOST_NETWORK = os.getenv("IB_GATEWAY_USE_HOST_NETWORK", "false").lower() == "true"

# API ports through socat (host port -> mapped to container port)
# Image-specific container ports:
#   Live: container 4003/7498
#   Paper: container 4004/7499
# Host ports are derived per account: base (4001 live / 4002 paper) + 2 * account index,
# so parallel gateway containers do not interfere with each other.

CONTAINER_SECRETS_PATH = "/run/secrets"


def build_docker_config(
    cfg,
    username: str | None = None,
    port_index: int = 0,
    trading_mode: str | None = None,
    image: str | None = None,
) -> dict[str, Any]:
    """Build docker configuration for one account's gateway container.

    Args:
      cfg: Application config.
      username: Gateway username override (defaults to the configured username).
      port_index: 0-based account index used to offset host ports so parallel
        containers do not interfere with each other.
      trading_mode: Per-account trading mode ("paper"/"live"), overrides config.
      image: Per-account Docker image (defaults to the globally configured image).
        tws-rdesktop images are exposed over RDP, all others over VNC.

    """
    _image = image or cfg.ib_gateway_docker_image
    _is_tws_image = "tws-rdesktop" in _image
    if _is_tws_image:
        CONTAINER_LIVE_API_PORT = 7498
        CONTAINER_PAPER_API_PORT = 7499
    else:
        CONTAINER_LIVE_API_PORT = 4003
        CONTAINER_PAPER_API_PORT = 4004

    effective_trading_mode = (trading_mode or cfg.ib_gateway_tradingmode).lower()
    if effective_trading_mode not in ("paper", "live"):
        raise ValueError(f"Invalid trading mode: {effective_trading_mode}")

    # Per-account host ports. API ports use stride 2 (each container maps both
    # its live and paper API port) so parallel containers never share a port.
    vnc_host_port = cfg.ib_gateway_vnc_port + port_index
    rdp_host_port = cfg.tws_rdp_port + port_index
    live_api_host_port = HOST_LIVE_API_PORT + 2 * port_index
    paper_api_host_port = HOST_PAPER_API_PORT + 2 * port_index

    effective_username = username or cfg.ib_gateway_username

    # Only the remote desktop port matching the image is mapped: tws-rdesktop
    # serves RDP, every other image serves VNC.
    desktop_ports = {
        f"{RDP_PORT_DOCKER}/tcp" if _is_tws_image else f"{VNC_PORT_DOCKER}/tcp": [
            {
                "HostIp": "127.0.0.1",
                "HostPort": str(rdp_host_port if _is_tws_image else vnc_host_port),
            }
        ],
    }

    docker_config: dict[str, Any] = {
        "image": _image,
        "ports": None
        if USE_HOST_NETWORK
        else {
            **desktop_ports,
            f"{CONTAINER_LIVE_API_PORT}/tcp": [
                {"HostIp": "127.0.0.1", "HostPort": str(live_api_host_port)},
            ],
            f"{CONTAINER_PAPER_API_PORT}/tcp": [
                {"HostIp": "127.0.0.1", "HostPort": str(paper_api_host_port)},
            ],
        },
        "environment": {
            "TWS_USERID": effective_username,
            "TRADING_MODE": effective_trading_mode,
            "READ_ONLY_API": "yes" if cfg.ib_gateway_readonly else "no",
            "AUTO_RESTART_TIME": os.getenv("IB_GATEWAY_AUTO_RESTART_TIME", ""),
        },
        "volumes": {},
    }

    for _env_var in _PASSTHROUGH_ENV_VARS:
        _host_value = os.getenv(_env_var)
        if _host_value is not None:
            docker_config["environment"][_env_var] = _host_value

    _tws_settings_host_path = cfg.ib_gateway_tws_settings_path
    if _tws_settings_host_path:
        _tws_settings_host_path = str(Path(_tws_settings_host_path).expanduser())

    if _is_tws_image:
        _default_tws_settings_container_path = "/config"
        _default_tws_settings_host_path = (
            Path(cfg.ib_gateway_data_path) / effective_username / "config"
        ).resolve()
    else:
        _default_tws_settings_container_path = "/home/ibkr/tws_settings"
        _default_tws_settings_host_path = (
            Path(cfg.ib_gateway_data_path) / effective_username / "tws_settings"
        ).resolve()

    _tws_settings_container_path = _default_tws_settings_container_path
    if not _tws_settings_host_path:
        _tws_settings_host_path = _default_tws_settings_host_path

    # Ensure the per-user TWS settings directory exists
    Path(_tws_settings_host_path).mkdir(parents=True, exist_ok=True)

    docker_config["environment"]["TWS_SETTINGS_PATH"] = _tws_settings_container_path
    docker_config["volumes"][_tws_settings_host_path] = {
        "bind": _tws_settings_container_path,
        "mode": "rw",
    }
    logger.debug(
        f"Bind-mounted {_tws_settings_host_path} -> "
        f"{_tws_settings_container_path} for TWS settings persistence"
    )

    if cfg.ib_gateway_vnc_password_file:
        vnc_password_file_host_path = str(
            Path(cfg.ib_gateway_vnc_password_file).expanduser(),
        )
    elif cfg.ib_gateway_vnc_password:
        vnc_password_file_host_path = None
    else:
        vnc_password_file_host_path = str(
            Path(cfg.ib_gateway_credentials_path, "vnc_password").expanduser(),
        )

    if vnc_password_file_host_path:
        docker_config["environment"]["VNC_SERVER_PASSWORD_FILE"] = (
            f"{CONTAINER_SECRETS_PATH}/vnc_password"
        )
        _vnc_secret_src = Path(vnc_password_file_host_path)
        if not _vnc_secret_src.exists():
            logger.warning(
                f"VNC password file {_vnc_secret_src} does not exist. "
                "The container may fail to start without it.",
            )
        else:
            docker_config["volumes"][str(_vnc_secret_src)] = {
                "bind": f"{CONTAINER_SECRETS_PATH}/vnc_password",
                "mode": "ro",
            }
            logger.debug(
                f"Bind-mounted {vnc_password_file_host_path} -> "
                f"{CONTAINER_SECRETS_PATH}/vnc_password",
            )
    elif cfg.ib_gateway_vnc_password:
        docker_config["environment"]["VNC_SERVER_PASSWORD"] = (
            cfg.ib_gateway_vnc_password
        )

    # Password file resolution: prefer the per-account file under the
    # credentials path (<credentials_path>/<username>) so each account uses its
    # own password. Fall back to the explicitly configured password file (legacy
    # single-account behavior) only if the per-account file does not exist.
    per_user_password_file = str(
        Path(cfg.ib_gateway_credentials_path, effective_username).expanduser(),
    )
    password_file_host_path: str | None = None
    if cfg.ib_gateway_password:
        password_file_host_path = None
    elif Path(per_user_password_file).exists() or not cfg.ib_gateway_password_file:
        password_file_host_path = per_user_password_file
    else:
        password_file_host_path = str(
            Path(cfg.ib_gateway_password_file).expanduser(),
        )

    if password_file_host_path:
        path_obj = Path(password_file_host_path)
        if not path_obj.exists():
            logger.warning(
                f"Password file {password_file_host_path} does not exist. "
                f"The container may fail to start without credentials.",
            )

        docker_config["environment"]["TWS_PASSWORD_FILE"] = (
            f"{CONTAINER_SECRETS_PATH}/tws_password"
        )
        _secret_src = Path(password_file_host_path)
        if not _secret_src.exists():
            logger.warning(
                f"Password file {password_file_host_path} does not exist. "
                "The container may fail to start without credentials.",
            )
        else:
            docker_config["volumes"][str(_secret_src)] = {
                "bind": f"{CONTAINER_SECRETS_PATH}/tws_password",
                "mode": "ro",
            }
            logger.debug(
                f"Bind-mounted {password_file_host_path} -> "
                f"{CONTAINER_SECRETS_PATH}/tws_password",
            )
    elif cfg.ib_gateway_password:
        docker_config["environment"]["TWS_PASSWORD"] = cfg.ib_gateway_password

    if cfg.password_file:
        abc_password_file_host_path = str(
            Path(cfg.password_file).expanduser(),
        )
    else:
        abc_password_file_host_path = str(
            Path(cfg.ib_gateway_credentials_path, "abc_password").expanduser(),
        )

    if abc_password_file_host_path:
        # tws-rdesktop images read the desktop user's password from
        # RDP_PASSWORD_FILE (see init-xrdp-user.sh) and ignore PASSWD_FILE;
        # jlesage-style images use PASSWD_FILE. Mount the same secret at the
        # same path and only vary the env var name.
        _abc_password_env_var = "RDP_PASSWORD_FILE" if _is_tws_image else "PASSWD_FILE"
        docker_config["environment"][_abc_password_env_var] = (
            f"{CONTAINER_SECRETS_PATH}/abc_password"
        )
        _abc_secret_src = Path(abc_password_file_host_path)
        if not _abc_secret_src.exists():
            logger.warning(
                f"abc_password file {_abc_secret_src} does not exist. "
                "The container may fail to start without it.",
            )
        else:
            docker_config["volumes"][str(_abc_secret_src)] = {
                "bind": f"{CONTAINER_SECRETS_PATH}/abc_password",
                "mode": "ro",
            }
            logger.debug(
                f"Bind-mounted {abc_password_file_host_path} -> "
                f"{CONTAINER_SECRETS_PATH}/abc_password",
            )

    _secret_mappings = []
    for _host_path, _vol_config in docker_config["volumes"].items():
        _secret_mappings.append(f"{_host_path} -> {_vol_config['bind']}")
    if _secret_mappings:
        logger.info(f"Secret files mapped: {', '.join(_secret_mappings)}")

    return docker_config


# Pass through image-defined env vars from the host environment only if
# they are explicitly set. If not set, the container applies its own
# defaults.
_PASSTHROUGH_ENV_VARS = [
    "TWS_ACCEPT_INCOMING",
    "TWOFA_TIMEOUT_ACTION",
    "TWOFA_DEVICE",
    "TWOFA_EXIT_INTERVAL",
    "RELOGIN_AFTER_TWOFA_TIMEOUT",
    "EXISTING_SESSION_DETECTED_ACTION",
    "BYPASS_WARNING",
    "ALLOW_BLIND_TRADING",
    "AUTO_LOGOFF_TIME",
    "TWS_COLD_RESTART",
    "SAVE_TWS_SETTINGS",
    "TIME_ZONE",
    "TWS_SETTINGS_PATH",
    "TWS_MASTER_CLIENT_ID",
    "JAVA_HEAP_SIZE",
    "SSH_TUNNEL",
    "SSH_OPTIONS",
    "SSH_ALIVE_INTERVAL",
    "SSH_ALIVE_COUNT",
    "SSH_PASSPHRASE",
    "SSH_PASSPHRASE_FILE",
    "SSH_REMOTE_PORT",
    "SSH_USER_TUNNEL",
    "SSH_RESTART",
    "SSH_VNC_PORT",
    "SSH_RDP_PORT",
    "PUID",
    "PGID",
    "PASSWD",
    "PASSWD_FILE",
    "START_SCRIPTS",
    "X_SCRIPTS",
    "IBC_SCRIPTS",
    "CUSTOM_CONFIG",
    "TWS_USERID_PAPER",
    "TWS_PASSWORD_PAPER",
    "TWS_PASSWORD_PAPER_FILE",
]


class IBKRGatewayDockerService:
    """Service for managing IBKR Gateway Docker container."""

    def __init__(
        self,
        username: str | None = None,
        port_index: int = 0,
        trading_mode: str | None = None,
        container_name: str | None = None,
        image: str | None = None,
    ) -> None:
        """Initialize the IBKR Gateway Docker service for one account.

        Args:
          username: Gateway username (container runs this user's session).
          port_index: 0-based account index offsetting all host ports so
            parallel gateway containers do not interfere with each other.
          trading_mode: Per-account trading mode ("paper"/"live").
          container_name: Container name (defaults to ibkr-gateway-<username>).
          image: Per-account Docker image (defaults to the globally configured
            image). tws-rdesktop images use different container API ports and are
            accessed over RDP instead of VNC.

        """
        self.client = docker.from_env()
        self._username = username
        self.port_index = port_index
        self.trading_mode = (trading_mode or config.ib_gateway_tradingmode).lower()
        self.image = image or config.ib_gateway_docker_image
        self.container_name = container_name or f"ibkr-gateway-{self._username}"
        self.api_port = (
            HOST_LIVE_API_PORT if self.trading_mode == "live" else HOST_PAPER_API_PORT
        ) + 2 * port_index
        self.container: docker.models.containers.Container | None = None
        self._health_check_semaphore = asyncio.Semaphore(1)
        self._last_health_check = 0
        self._health_check_interval = 2
        self._health_cache: tuple[float, bool] | None = None
        self._health_cache_ttl = 30
        self._connection_timeout = config.ib_connection_timeout
        self._gateway_timeout = config.ib_gateway_timeout
        self._data_dir = Path(config.ib_gateway_data_path)
        self._compose_dir = self._data_dir / ".docker"
        self._compose_file = (
            self._compose_dir / f"docker-compose.{self.container_name}.yml"
        )
        self._compose_last_success = (
            self._compose_dir / f"docker-compose.{self.container_name}.last-success.yml"
        )

    def _get_compose_paths(self) -> tuple[Path, Path]:
        """Return the current and last-success compose file paths."""
        return self._compose_file, self._compose_last_success

    def _access_url(self) -> str:
        """Return the RDP/VNC access URL for this account's container."""
        try:
            registry = get_account_registry()
            account = registry.get_by_username(self._username)
            if account is not None:
                access_type, access_port = remote_desktop_access(account)
                return f"{access_type}://localhost:{access_port}"
        except Exception:
            pass
        return "http://localhost:8000"

    def _get_docker_config(self) -> dict[str, Any]:
        """Get the docker config for this account's container."""
        return build_docker_config(
            config,
            username=self._username,
            port_index=self.port_index,
            trading_mode=self.trading_mode,
            image=self.image,
        )

    def _generate_compose(self, docker_config: dict[str, Any]) -> dict[str, Any]:
        """Generate a docker-compose dict from the current docker_config."""
        ports = docker_config.get("ports") or {}
        environment = dict(docker_config.get("environment") or {})
        volumes = docker_config.get("volumes") or {}

        services: dict[str, Any] = {
            self.container_name: {
                "image": docker_config["image"],
                "container_name": self.container_name,
                "environment": environment,
                "volumes": [],
                "ports": [],
                "restart": "unless-stopped",
            }
        }
        service = services[self.container_name]

        if USE_HOST_NETWORK:
            service["network_mode"] = "host"
        else:
            for container_port, host_bindings in ports.items():
                port_number = container_port.replace("/tcp", "")
                for binding in host_bindings:
                    host_port = binding.get("HostPort", port_number)
                    host_ip = binding.get("HostIp", "127.0.0.1")
                    service["ports"].append(f"{host_ip}:{host_port}:{port_number}")

        for host_path, vol_config in volumes.items():
            bind = vol_config.get("bind", host_path)
            mode = vol_config.get("mode", "rw")
            service["volumes"].append(f"{host_path}:{bind}:{mode}")

        return {"services": services}

    def _write_compose(self, compose: dict[str, Any], path: Path) -> None:
        """Write compose dict to a YAML file."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(compose, sort_keys=False))

    def _compose_fingerprint(self, docker_config: dict[str, Any]) -> str:
        """Return a stable fingerprint for the generated compose content."""
        compose = self._generate_compose(docker_config)
        payload = yaml.safe_dump(compose, sort_keys=True)
        return hashlib.sha256(payload.encode()).hexdigest()

    def _pull_image_with_progress(self, image_name: str) -> None:
        """Pull a Docker image and log download progress."""
        for chunk in self.client.api.pull(image_name, stream=True, decode=True):
            if "id" in chunk and "progress" in chunk:
                logger.info(f"  [{chunk['id']}] {chunk['status']} {chunk['progress']}")
            elif "status" in chunk:
                logger.info(f"  {chunk['status']}")

    async def start_gateway(self) -> bool:
        """Start this account's IBKR Gateway container."""
        self._health_cache = None
        try:
            current_compose, last_success = self._get_compose_paths()
            docker_config = self._get_docker_config()
            new_compose = self._generate_compose(docker_config)
            new_content = yaml.safe_dump(new_compose, sort_keys=False)
            new_hash = hashlib.sha256(new_content.encode()).hexdigest()

            old_hash = None
            if last_success.exists():
                old_hash = hashlib.sha256(last_success.read_bytes()).hexdigest()

            config_changed = old_hash != new_hash

            if config_changed:
                logger.info("Generated compose differs from last success; rotating")
                try:
                    existing_container = self.client.containers.get(self.container_name)
                    if existing_container.status == "running":
                        logger.info(
                            "Stopping running container before compose rotation"
                        )
                        existing_container.stop(timeout=self._connection_timeout)
                    existing_container.remove(force=True)
                except docker.errors.NotFound:
                    pass

                if last_success.exists():
                    backup = last_success.with_suffix(".last-success.bak")
                    if backup.exists():
                        backup.unlink()
                    last_success.replace(backup)

                self._write_compose(new_compose, current_compose)
                logger.info(f"Wrote new compose file: {current_compose}")

            try:
                existing_container = self.client.containers.get(self.container_name)
                if existing_container.status == "running":
                    running_image = existing_container.attrs["Config"]["Image"]
                    requested_image = docker_config["image"]
                    if running_image == requested_image and not config_changed:
                        logger.debug(
                            f"Container {self.container_name} is already running "
                            f'with image "{requested_image}"',
                        )
                        self.container = existing_container
                        return True
                    logger.info(
                        f"Container {self.container_name} running with image "
                        f'"{running_image}", but "{requested_image}" was requested; restarting',
                    )
                    existing_container.stop(timeout=self._connection_timeout)
                    existing_container.remove(force=True)
                else:
                    existing_container.remove(force=True)
            except docker.errors.NotFound:
                pass

            # Check if the image exists locally, pull only if missing
            try:
                self.client.images.get(docker_config["image"])
                logger.debug(f'Image "{docker_config["image"]}" found locally')
            except docker.errors.ImageNotFound:
                logger.info(
                    f'Image "{docker_config["image"]}" not found locally, pulling...'
                )
                self._pull_image_with_progress(docker_config["image"])
                logger.info(f'Image "{docker_config["image"]}" pulled successfully')

            # Container configuration
            container_config = {
                "image": docker_config["image"],
                "name": self.container_name,
                "environment": docker_config["environment"],
                "volumes": docker_config["volumes"],
                "detach": True,
                "restart_policy": {"Name": "unless-stopped"},
            }
            if USE_HOST_NETWORK:
                container_config["network_mode"] = "host"
            else:
                container_config["ports"] = docker_config["ports"]

            # Start the container
            access_url = self._access_url()
            logger.info(
                f'Starting IBKR Gateway container using image: "{docker_config["image"]}" Access: {terminal_link(access_url)}',
            )
            self.container = self.client.containers.run(**container_config)

            # Wait for container to be ready
            if not await self.wait_for_container_ready():
                logger.error("Container failed to become ready")
                return False

            # Persist compose on successful start
            self._write_compose(new_compose, last_success)
            logger.info(f"Persisted successful compose file: {last_success}")

        except Exception:
            logger.exception("Failed to start IBKR Gateway container")
            return False
        else:
            access_url = self._access_url()
            logger.debug(
                f"IBKR Gateway container started successfully! Access: {terminal_link(access_url)}"
            )
            return True

    async def health_check(self) -> bool:
        """Check if the IBKR Gateway container is running (non-blocking, async).

        The probe opens a real IB API connection, so a fresh result is cached for
        ``_health_cache_ttl`` seconds. Without that, every ``/gateway/status`` call
        reconnects to the gateway and the endpoint takes seconds instead of
        milliseconds.
        """
        current_time = time.time()

        # Serve a recent probe result without touching the gateway.
        if self._health_cache is not None:
            cached_at, cached_value = self._health_cache
            if current_time - cached_at < self._health_cache_ttl:
                return cached_value

        # Rate limiting: don't check too frequently
        if current_time - self._last_health_check < self._health_check_interval:
            await asyncio.sleep(
                self._health_check_interval - (current_time - self._last_health_check),
            )

        async with self._health_check_semaphore:
            # Another waiter may have refreshed the cache while we waited.
            now = time.time()
            if (
                self._health_cache is not None
                and now - self._health_cache[0] < self._health_cache_ttl
            ):
                return self._health_cache[1]
            self._last_health_check = now
            result = await self._sync_health_check()
            self._health_cache = (time.time(), result)
            return result

    async def _sync_health_check(self) -> bool:
        """Check health asynchronously by connecting and verifying IBKR app is ready."""
        ib = None
        try:
            ib = IB()
            await ib.connectAsync("127.0.0.1", self.api_port, 1111)
            if not ib.isConnected():
                return False
            # The login handshake carries the server version: a non-zero value
            # proves the IBKR app completed the handshake, so the API is fully
            # initialized and not just the port open. ib_async 2.x has no
            # reqServerVersion request - the version arrives with connectAsync.
            return ib.client.serverVersion() > 0
        except Exception as e:
            logger.debug(f"IBKR health check probe failed: {e}")
            return False
        finally:
            if ib:
                ib.disconnect()

    async def wait_for_container_ready(self) -> bool:
        """Wait for the IBKR Gateway container to be ready."""
        timer = 0
        check_interval = 5

        ib_async_logger = logging.getLogger("ib_async")
        original_level = ib_async_logger.level
        ib_async_logger.setLevel(logging.CRITICAL)

        while True:
            if timer >= self._gateway_timeout:
                logger.error(
                    f"IBKR Gateway not ready after {self._gateway_timeout} seconds"
                )
                ib_async_logger.setLevel(original_level)
                return False

            await asyncio.sleep(check_interval)
            timer += check_interval
            if await self.health_check():
                break

            logger.info(
                f"Waiting for IBKR Gateway container to become ready "
                f"({timer}/{self._gateway_timeout}s elapsed)"
            )

        ib_async_logger.setLevel(original_level)

        logger.debug(f"IBKR Gateway container is ready after {timer} seconds")

        return True

    async def get_container_status(self) -> dict[str, Any]:
        """Get the status of the IBKR Gateway container."""
        try:
            # Check if container exists and get its status.
            # docker-py caches ``attrs`` at fetch time and only refreshes it via
            # ``reload()``. A container object held from startup would otherwise keep
            # reporting its pre-start snapshot ("created" with a zero StartedAt) for
            # the rest of its life, which in turn skips the health check below since
            # status never equals "running". Refresh before reading.
            container = self.container
            if container is not None:
                try:
                    await asyncio.to_thread(container.reload)
                except docker.errors.NotFound:
                    logger.debug(
                        f"Container {self.container_name} vanished, re-resolving"
                    )
                    container = None

            if container is None:
                try:
                    container = await asyncio.to_thread(
                        self.client.containers.get,
                        self.container_name,
                    )
                except docker.errors.NotFound:
                    return {
                        "status": "not_found",
                        "health": "unknown",
                        "created": None,
                        "started": None,
                        "finished": None,
                        "age": None,
                    }

            container_info = container.attrs

            # Extract container state information
            state = container_info["State"]
            status = state["Status"]

            # Get timestamps
            created = container_info.get("Created")
            started = state.get("StartedAt")
            finished = state.get("FinishedAt")
            created_time = datetime.fromisoformat(created)
            age = (datetime.now(UTC) - created_time).total_seconds()

            # Perform health check if container is running
            health_status = "unknown"
            if status == "running":
                try:
                    is_healthy = await self.health_check()
                    health_status = "healthy" if is_healthy else "unhealthy"
                except Exception:
                    health_status = "health_check_failed"

        except Exception:
            logger.exception("Failed to get container status")
            return {
                "status": "error",
                "health": "unknown",
                "created": None,
                "started": None,
                "finished": None,
                "age": None,
            }
        else:
            return {
                "status": status,
                "health": health_status,
                "created": created,
                "started": started,
                "finished": finished,
                "age": age,
            }

    async def get_container_logs(self, tail: int = 100) -> str:
        """Get the logs from the IBKR Gateway container."""
        if self.container:
            return self.container.logs(tail=tail).decode("utf-8")
        return "Container not found"

    async def stop_gateway(self, *, persist: bool = False) -> bool:
        """Stop the IBKR Gateway container."""
        if persist:
            logger.debug("Persisting IBKR Gateway container")
            return True

        self._health_cache = None
        try:
            if self.container:
                logger.debug("Stopping IBKR Gateway container...")
                self.container.stop(timeout=self._connection_timeout)
                self.container.remove(force=True)
                self.container = None
                logger.debug("IBKR Gateway container stopped and removed")
                return True
            try:
                container = self.client.containers.get(self.container_name)
                container.stop(timeout=self._connection_timeout)
                container.remove(force=True)
                logger.debug("IBKR Gateway container stopped and removed")
            except docker.errors.NotFound:
                logger.debug("No IBKR Gateway container found to stop")
                return True
        except Exception:
            logger.exception("Failed to stop IBKR Gateway container")
            return False
        else:
            return True

    def __del__(self) -> None:
        """Cleanup when the service is destroyed."""
        try:
            if hasattr(self, "client"):
                self.client.close()
        except Exception:
            logger.exception("Failed to cleanup IBKR Gateway Docker service")
