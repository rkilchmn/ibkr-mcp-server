"""Configuration for the application."""

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# Image used when an account in accounts.yaml does not specify docker_image.
# tws-rdesktop images ("...tws-rdesktop:...") are reached over RDP, all
# others (ib-gateway) over VNC.
DEFAULT_GATEWAY_IMAGE = "ghcr.io/gnzsnz/ib-gateway:stable"


class Config(BaseSettings):
  """Global configuration for the application."""

  model_config = SettingsConfigDict(populate_by_name=True)

  ib_gateway_username: str
  ib_gateway_password: str | None = None
  ib_gateway_password_file: str | None = None
  ib_gateway_credentials_path: str = "~/.secrets/ib-gateway"
  ib_gateway_data_path: str = "ib-gateway-data"
  application_port: int = 8000
  log_level: str = "INFO"
  mode: str = "PROD"

  # Non-essential parameters
  enable_file_logging: bool = False
  log_file_path: str = "logs/app.log"

  # IBKR Gateway parameters
  ib_gateway_persist: bool = False
  ib_gateway_host: str = "localhost"
  ib_gateway_vnc_port: int = 5900
  ib_gateway_port: int = 4002
  ib_command_server_port: int = 7462
  ib_gateway_tradingmode: str = "paper"
  ib_gateway_readonly: bool = True
  ib_gateway_vnc_password: str | None = None
  ib_gateway_vnc_password_file: str | None = None
  ib_gateway_docker_image: str = Field(
    default=DEFAULT_GATEWAY_IMAGE,
    validation_alias=AliasChoices(
      "ib_gateway_docker_image",
      "IB_GATEWAY_DOCKER_IMAGE",
    ),
  )
  password_file: str | None = None
  tws_rdp_port: int = 3389
  ib_gateway_tws_settings_path: str | None = None
  mcp_transport: str = "streamable-http"

  # Timeout configuration (in seconds)
  ib_connection_timeout: int = 300
  ib_gateway_timeout: int = 300
  ib_request_timeout: int = 10
  # How many 0.5s polling cycles a bulk market-data request may go without a
  # *newly arriving* quote before it stops waiting for the stragglers. IBKR
  # accepts a subscription for a contract it will never quote (an expired or
  # unsubscribed leg) and simply sends nothing, so without this every such
  # contract costs the full ib_request_timeout.
  #
  # 0 disables the early exit. A tight window truncates slow-but-alive
  # streams: measured on a 103-con_id bulk request, 4 cycles (2s) returned 31
  # quotes where the full 10s wait returned 67, and the caller then counted
  # those missing legs as misses and wrote them off. ib_request_timeout already
  # bounds the wait, so the default is off; contracts IBKR actually rejects are
  # still dropped up front through errorEvent (see get_tickers).
  ib_md_quiesce_cycles: int = 0
  # Per-ticker no-data deadline (seconds) for bulk market-data requests. A
  # ticker that has sent nothing for this long is a phantom: reqMktData
  # accepted it, but the account has no entitlement (or the contract is
  # delisted), so IBKR never quotes it and sends no error event -- only a
  # deadline stops it from holding the whole batch for the full
  # ib_request_timeout. Tickers that did send data are never dropped; the
  # silent ones are simply absent from the response, and the caller counts
  # them as misses (a merely-slow leg is re-asked on the next pass and only
  # written off after two consecutive misses).
  #
  # Keep below ib_request_timeout or the timeout path wins first. 0 disables.
  # The default is deliberately conservative: on a healthy gateway the first
  # quotes of a cold 103-con_id batch keep arriving for seconds (31 of 103 at
  # 2s, 67 at 10s were measured), and a tighter value truncates the late
  # arrivals -- see the ib_md_quiesce_cycles note above for that failure mode.
  ib_md_dead_ticker_seconds: float = 8


class ConfigManager:
  """Singleton class to manage the global config."""

  _instance: Config = None

  @classmethod
  def get_config(cls) -> Config:
    """Get the global config instance."""
    if cls._instance is None:
      cls._instance = Config()
    return cls._instance

  @classmethod
  def init_config(
    cls,
    ib_gateway_username: str,
    application_port: int,
    ib_gateway_password: str | None = None,
    ib_gateway_password_file: str | None = None,
    log_level: str = "INFO",
    mode: str = "PROD",
    ib_gateway_tradingmode: str = "paper",
    ib_gateway_readonly: bool = True,
    ib_gateway_vnc_password: str | None = None,
    ib_gateway_vnc_password_file: str | None = None,
    ib_gateway_docker_image: str = DEFAULT_GATEWAY_IMAGE,
    password_file: str | None = None,
    tws_rdp_port: int = 3389,
    ib_gateway_vnc_port: int = 5900,
    ib_gateway_tws_settings_path: str | None = None,
    ib_gateway_credentials_path: str | None = None,
    ib_gateway_data_path: str | None = None,
    mcp_transport: str = "streamable-http",
  ) -> Config:
    """Initialize the global config with CLI parameters.

    Args:
        ib_gateway_username: IBKR Gateway username
        ib_gateway_password: IBKR Gateway password
          (optional, for backward compatibility)
        ib_gateway_password_file: Host path to the password file
          (defaults to ~/.secrets/ibkr/<USERNAME>)
        application_port: Port to run the application on
        log_level: Logging level
        mode: Application mode (PROD/DEV)
        ib_gateway_tradingmode: Trading mode (paper/live)
        ib_gateway_readonly: IBKR Gateway read-only mode
        ib_gateway_vnc_password: VNC password to enable x11vnc
        ib_gateway_vnc_password_file: Host path to the VNC password file
          (defaults to ~/.secrets/ibkr-gateway/vnc_password)
        ib_gateway_docker_image: Docker image used for accounts that do not
          set docker_image in accounts.yaml
        password_file: Host path to the abc password file
          (defaults to ~/.secrets/ibkr-gateway/abc_password)
        tws_rdp_port: Host port for container-side RDP (default: 3389)
        ib_gateway_tws_settings_path: Host path for TWS settings persistence
          (defaults to <ib_gateway_data_path>/<username>/tws_settings for ib-gateway,
          <ib_gateway_data_path>/<username>/config for tws-rdesktop)
        mcp_transport: MCP transport type (streamable-http or sse)

    """
    config_kwargs = {}

    config_kwargs["ib_gateway_username"] = ib_gateway_username
    if ib_gateway_password:
      config_kwargs["ib_gateway_password"] = ib_gateway_password
    if ib_gateway_password_file:
      config_kwargs["ib_gateway_password_file"] = ib_gateway_password_file
    config_kwargs["application_port"] = application_port
    config_kwargs["log_level"] = log_level
    config_kwargs["mode"] = mode
    config_kwargs["ib_gateway_tradingmode"] = ib_gateway_tradingmode
    config_kwargs["ib_gateway_readonly"] = ib_gateway_readonly
    if ib_gateway_vnc_password:
      config_kwargs["ib_gateway_vnc_password"] = ib_gateway_vnc_password
    if ib_gateway_vnc_password_file:
      config_kwargs["ib_gateway_vnc_password_file"] = ib_gateway_vnc_password_file
    if ib_gateway_docker_image:
      config_kwargs["ib_gateway_docker_image"] = ib_gateway_docker_image
    if password_file:
      config_kwargs["password_file"] = password_file
    config_kwargs["tws_rdp_port"] = tws_rdp_port
    config_kwargs["ib_gateway_vnc_port"] = ib_gateway_vnc_port
    if ib_gateway_tws_settings_path:
      config_kwargs["ib_gateway_tws_settings_path"] = ib_gateway_tws_settings_path
    if ib_gateway_credentials_path:
      config_kwargs["ib_gateway_credentials_path"] = ib_gateway_credentials_path
    if ib_gateway_data_path:
      config_kwargs["ib_gateway_data_path"] = ib_gateway_data_path
    config_kwargs["mcp_transport"] = mcp_transport
    cls._instance = Config(**config_kwargs)
    return cls._instance

  @classmethod
  def update_username(cls, username: str) -> Config:
    """Update the username in the existing config and return updated config."""
    if cls._instance is None:
      raise RuntimeError("Config not initialized. Call init_config first.")
    # Create new config with updated username, preserving other settings
    config_dict = cls._instance.model_dump()
    config_dict["ib_gateway_username"] = username
    cls._instance = Config(**config_dict)
    return cls._instance


# Convenience functions
def get_config() -> Config:
  """Get the global config instance."""
  return ConfigManager.get_config()


def init_config(
  ib_gateway_username: str,
  application_port: int,
  ib_gateway_password: str | None = None,
  ib_gateway_password_file: str | None = None,
  log_level: str = "INFO",
  mode: str = "PROD",
  ib_gateway_tradingmode: str = "paper",
  ib_gateway_readonly: bool = True,
    ib_gateway_vnc_password: str | None = None,
    ib_gateway_vnc_password_file: str | None = None,
    ib_gateway_docker_image: str = DEFAULT_GATEWAY_IMAGE,
    password_file: str | None = None,
    tws_rdp_port: int = 3389,
    ib_gateway_vnc_port: int = 5900,
  ib_gateway_tws_settings_path: str | None = None,
    ib_gateway_credentials_path: str | None = None,
    ib_gateway_data_path: str | None = None,
    mcp_transport: str = "streamable-http",
  ) -> Config:
    """Initialize the global config with CLI parameters.

    Args:
        ib_gateway_username: IBKR Gateway username
        ib_gateway_password: IBKR Gateway password
        (optional, for backward compatibility)
        ib_gateway_password_file: Host path to the password file
        (defaults to ~/.secrets/ibkr/<USERNAME>)
        application_port: Port to run the application on
        log_level: Logging level
        mode: Application mode (PROD/DEV)
        ib_gateway_tradingmode: Trading mode (paper/live)
        ib_gateway_readonly: IBKR Gateway read-only mode
        ib_gateway_vnc_password: VNC password to enable x11vnc
        ib_gateway_vnc_password_file: Host path to the VNC password file
        (defaults to ~/.secrets/ibkr-gateway/vnc_password)
        ib_gateway_docker_image: Docker image used for accounts that do not
          set docker_image in accounts.yaml
        password_file: Host path to the abc password file
        (defaults to ~/.secrets/ibkr-gateway/abc_password)
        tws_rdp_port: Host port for container-side RDP (default: 3389)
        ib_gateway_tws_settings_path: Host path for TWS settings persistence
mcp_transport: MCP transport type (streamable-http or sse)

    """
    return ConfigManager.init_config(
        ib_gateway_username=ib_gateway_username,
        ib_gateway_password=ib_gateway_password,
        ib_gateway_password_file=ib_gateway_password_file,
        application_port=application_port,
        log_level=log_level,
        mode=mode,
        ib_gateway_tradingmode=ib_gateway_tradingmode,
        ib_gateway_readonly=ib_gateway_readonly,
        ib_gateway_vnc_password=ib_gateway_vnc_password,
        ib_gateway_vnc_password_file=ib_gateway_vnc_password_file,
        ib_gateway_docker_image=ib_gateway_docker_image,
        password_file=password_file,
        tws_rdp_port=tws_rdp_port,
        ib_gateway_vnc_port=ib_gateway_vnc_port,
        ib_gateway_tws_settings_path=ib_gateway_tws_settings_path,
        ib_gateway_credentials_path=ib_gateway_credentials_path,
        ib_gateway_data_path=ib_gateway_data_path,
        mcp_transport=mcp_transport,
      )
