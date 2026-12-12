"""Market data operations."""
import asyncio
import pandas as pd
import exchange_calendars as ecals
import datetime as dt
from ib_async import util
from ib_async.contract import Contract

from .client import IBClient
from .contracts import ContractClient
from app.api.ibkr.ib_constants import LIVE, DELAYED_FROZEN
from app.core.setup_logging import logger
from app.models import MarketData, GreeksData, BarData

# errorEvents that mean "this ticker will never quote": 200 "no security
# definition", 10089/10091 "requires additional subscription for API", 10168
# "not subscribed, delayed not enabled". IBKR's errorEvent also fires for
# warnings (2100..2199) and transient states -- e.g. 2187 "generic tick data
# not available on delayed fallback", 10197 "competing live session", 101
# "max tickers reached" -- where the quote still arrives, so those must not
# count as rejections.
_TERMINAL_MARKET_DATA_ERRORS = frozenset({200, 10089, 10091, 10168})

# How many contracts one log line names before collapsing into "+N more". The
# point of naming them is to identify the offenders, not to dump a hundred
# con_ids into the log when a whole chunk is dead.
_DESCRIBE_LIMIT = 10


def _describe_tickers(tickers: list, limit: int = _DESCRIBE_LIMIT) -> str:
  """Name tickers for a log line as "SYMBOL(conId,secType)", capped at *limit*.

  A count of missing quotes does not say *which* contracts went unanswered, and
  that is the only way to tell an expired option from an unsubscribed leg or a
  delisted ticker. Options carry a localSymbol that already names expiry,
  strike and right; anything else falls back to its symbol.
  """
  labels = []
  for ticker in tickers:
    contract = getattr(ticker, "contract", None)
    if contract is None:
      labels.append("?")
      continue
    symbol = (
      getattr(contract, "localSymbol", "")
      or getattr(contract, "symbol", "")
      or "?"
    )
    sec_type = getattr(contract, "secType", "") or ""
    con_id = getattr(contract, "conId", "")
    labels.append(f"{symbol}({con_id},{sec_type})" if sec_type else f"{symbol}({con_id})")
  if len(labels) <= limit:
    return ", ".join(labels)
  return ", ".join(labels[:limit]) + f", +{len(labels) - limit} more"


def _has_quote(ticker) -> bool:
  """True when at least one *real* quote field has arrived on *ticker*.

  ``ticker.time`` is stamped by ib_async's tcpDataProcessed for every
  pending ticker whenever any TCP data lands, and the frozen farm
  trickles a contract's snapshot in stages: a bare tick (time only)
  within the first second, IBKR's -1/0 "empty price" markers around 4s,
  and the real bid/ask/last burst seconds later (~5s for stocks, ~8s for
  options, greeks trailing). "Has time" therefore means "some tick
  arrived", not "a quote arrived" -- requiring a positive price/volume
  field keeps the wait alive until the burst completes. nan and the -1/0
  markers do not count.
  """
  for value in (ticker.bid, ticker.ask, ticker.last, ticker.close, ticker.volume):
    if value is not None and value > 0:
      return True
  return False


class MarketDataClient(IBClient):
  """Market data operations."""

  def __init__(self) -> None:
    """Initialize the MarketDataClient."""
    super().__init__()
    self.contract_client = ContractClient()
    self.contract_client.ib = self.ib

  def _get_session_close(self, liquid_hours: str, target_date: str) -> str | None:
    """Parse the liquidHours string to get the closing time for a target date.
    
    Args:
      liquid_hours: The liquidHours string from contract details (e.g., "20250220:0900-1600;20250221:CLOSED")
      target_date: The target date in YYYYMMDD format
      
    Returns:
      The closing time as HHMM string (e.g., "1600"), or None if the market is closed that day
    """
    if not liquid_hours:
      return None
      
    sessions = liquid_hours.split(';')
    
    for session in sessions:
      if not session:
        continue
        
      # Check if this session matches the target date
      if session.startswith(target_date):
        # Check if market is closed
        if "CLOSED" in session:
          return None
        
        # Extract the hours part (format may be "YYYYMMDD:HHMM-HHMM" or "YYYYMMDD:HHMM-YYYYMMDD:HHMM")
        if ':' in session:
          _, hours = session.split(':', 1)
          if '-' in hours:
            close_time = hours.split('-')[-1].strip()
            if ':' in close_time:
              close_time = close_time.split(':')[-1]
            return close_time
    
    return None

  def _is_market_open(self, exchange : str = 'NYSE') -> bool:
      """Check if the market is open."""
      try:
        calendar = ecals.get_calendar(exchange)
        return calendar.is_trading_minute(dt.datetime.now(dt.UTC))
      except Exception as e:
        logger.error(f"Error checking market status: {e}")
        return False

  def _valid_value(self, value, value_type: type):
    """Validate and convert a value to the specified type.
    
    Args:
      value: The value to validate
      value_type: The type to convert to (float or int)
      
    Returns:
      The valid value as the specified type
      None: If the value cannot be converted or is invalid (nan, inf, etc.)
    """
    if not value:
      return None
    if str(value).lower() in ['nan', 'inf', '-inf', '-1', '-1.0', '-2.0']:
      return None
    try:
      return value_type(value)
    except (ValueError, TypeError):
      return None

  def _get_ticker_fields(self, ticker) -> dict:
      """Extract all comparable fields from a ticker object for change detection.
      
      Returns a dictionary of field names to values, excluding methods and private attributes.
      """
      fields = {}
      for attr in dir(ticker):
          # Skip private attributes, methods, and special attributes
          if attr.startswith('_'):
              continue
          # Skip methods
          if callable(getattr(ticker, attr, None)):
              continue
          # Get the value
          value = getattr(ticker, attr)
          # Skip event-like attributes (they have .wait() method)
          if hasattr(value, 'wait') and hasattr(value, 'clear'):
              continue
          fields[attr] = value
      return fields

  def _process_tickers(self, tickers: list[dict], timezone_mapping: dict[int, str] | None = None) -> list[MarketData]:
    """Process tickers to extract required fields."""
    if not tickers:
      # util.df([]) returns None; every caller below would subscript it.
      return []
    result = util.df(tickers)
    result["contract_id"] = result["contract"].apply(lambda x: x.conId)
    result["symbol"] = result["contract"].apply(lambda x: x.localSymbol)
    result["sec_type"] = result["contract"].apply(lambda x: x.secType)
    result["greeks"] = result.apply(self._greek_extraction, axis=1)
    result["timestamp"] = result.apply(
      lambda row: self._convert_timestamp_to_timezone(row.get("time"), row.get("contract_id"), timezone_mapping),
      axis=1,
    )
    result["last_trade_time"] = result.apply(
      lambda row: self._convert_to_contract_timezone(row, timezone_mapping),
      axis=1,
    )
    result["market_data_type"] = result["marketDataType"]

    # Convert DataFrame to list of Pydantic models
    ticker_list = []
    for _, row in result.iterrows():
      ticker_data = MarketData(
        contract_id=row["contract_id"],
        symbol=row["symbol"],
        sec_type=row["sec_type"],
        last=self._valid_value(row.get("last"), float),
        close=self._valid_value(row.get("close"), float),
        bid=self._valid_value(row.get("bid"), float),
        ask=self._valid_value(row.get("ask"), float),
        bid_size=self._valid_value(row.get("bidSize"), int),
        ask_size=self._valid_value(row.get("askSize"), int),
        high=self._valid_value(row.get("high"), float),
        low=self._valid_value(row.get("low"), float),
        volume=self._valid_value(row.get("volume"), int),
        mark=self._valid_value(row.get("mark"), float),
        high_52_week=self._valid_value(row.get("high52"), float),
        low_52_week=self._valid_value(row.get("low52"), float),
        open_interest=(
          self._valid_value(row.get("openInterest"), int)
          or self._valid_value(row.get("callOpenInterest"), int)
          or self._valid_value(row.get("putOpenInterest"), int)
        ),
        greeks=row["greeks"],
        timestamp=row["timestamp"] or "",
        last_trade_time=None
        if pd.isna(row.get("last_trade_time"))
        else row.get("last_trade_time"),
        market_data_type=row["market_data_type"],
      )
      ticker_list.append(ticker_data)

    return ticker_list

  def _convert_timestamp_to_timezone(self, timestamp, contract_id: int, timezone_mapping: dict[int, str] | None) -> str | None:
    """Convert ticker time to contract's timezone."""
    if not timezone_mapping:
      if pd.notna(timestamp):
        return timestamp.isoformat()
      return None

    timezone_str = timezone_mapping.get(contract_id)
    if not timezone_str or pd.isna(timestamp):
      if pd.notna(timestamp):
        return timestamp.isoformat()
      return None

    try:
      from zoneinfo import ZoneInfo
      utc_time = timestamp.replace(tzinfo=ZoneInfo("UTC"))
      return utc_time.astimezone(ZoneInfo(timezone_str)).isoformat()
    except Exception:
      if pd.notna(timestamp):
        return timestamp.isoformat()
      return None

  def _convert_to_contract_timezone(self, row: pd.Series, timezone_mapping: dict[int, str] | None) -> str | None:
    """Convert last_trade_time to contract's timezone if mapping provided."""
    if not timezone_mapping:
      # Fallback to original UTC timestamp when no mapping
      if pd.notna(row.get("lastTimestamp")):
        return row["lastTimestamp"].isoformat()
      elif pd.notna(row.get("delayedLastTimestamp")):
        return row["delayedLastTimestamp"].isoformat()
      return None

    contract_id = row.get("contract_id")
    timezone_str = timezone_mapping.get(contract_id)

    if not timezone_str:
      if pd.notna(row.get("lastTimestamp")):
        return row["lastTimestamp"].isoformat()
      elif pd.notna(row.get("delayedLastTimestamp")):
        return row["delayedLastTimestamp"].isoformat()
      return None

    try:
      from zoneinfo import ZoneInfo
      if pd.notna(row.get("lastTimestamp")):
        utc_time = row["lastTimestamp"].replace(tzinfo=ZoneInfo("UTC"))
        return utc_time.astimezone(ZoneInfo(timezone_str)).isoformat()
      elif pd.notna(row.get("delayedLastTimestamp")):
        utc_time = row["delayedLastTimestamp"].replace(tzinfo=ZoneInfo("UTC"))
        return utc_time.astimezone(ZoneInfo(timezone_str)).isoformat()
      return None
    except Exception:
      if pd.notna(row.get("lastTimestamp")):
        return row["lastTimestamp"].isoformat()
      elif pd.notna(row.get("delayedLastTimestamp")):
        return row["delayedLastTimestamp"].isoformat()
      return None

  def _greek_extraction(self, ticker: pd.Series) -> GreeksData | None:
    """Extract greeks from a ticker.

    Only extract greeks for options contracts, use modelGreeks.
    Invalid values (null, -1, -2, etc.) are filtered out.
    """
    if (
      ticker.sec_type == "OPT" and
      hasattr(ticker, "modelGreeks") and
      ticker.modelGreeks
    ):
      delta = self._valid_value(ticker.modelGreeks.delta, float)
      gamma = self._valid_value(ticker.modelGreeks.gamma, float)
      vega = self._valid_value(ticker.modelGreeks.vega, float)
      theta = self._valid_value(ticker.modelGreeks.theta, float)
      implied_vol = self._valid_value(ticker.modelGreeks.impliedVol, float)
      
      # Only return GreeksData if at least one value is valid
      if delta is not None or gamma is not None or vega is not None or theta is not None or implied_vol is not None:
        return GreeksData(
          delta=delta,
          gamma=gamma,
          vega=vega,
          theta=theta,
          implied_vol=implied_vol,
        )
    return None

  async def get_tickers(
    self,
    symbol: str,
    sec_type: str,
    exchange: str,
    currency: str,
    contract_ids: list[int] | int | None,
    subscription_type: str = "realtime",
    snapshot: bool = False
  ) -> list[dict]:
    """Get tickers for a list of contract IDs, single contract ID, or symbol.

    Args:
        contract_ids: List of contract IDs, a single contract ID, or None.
        symbol: Symbol to get data for (optional if contract_ids is provided).
          If provided, will be resolved to contract_id.
        sec_type: Security type (used with symbol, default: STK)
        exchange: Exchange (used with symbol, default: SMART)
        currency: Currency (used with symbol, default: USD)
        subscription_type: Type of market data subscription ("realtime" or "delayed").
        snapshot: If True, return fast one-time snapshot without waiting for streaming data.

    Returns:
        List of tickers for the given contract IDs.

    """
    try:
      await self._connect()
      if contract_ids is None:
        # Create contract from symbol details
        contracts = [Contract(symbol=symbol, secType=sec_type, exchange=exchange, currency=currency)]
      else:
        contracts = [Contract(conId=contract_id) for contract_id in contract_ids]
        
      qualified_contracts = []
      batch_size = 10
      for i in range(0, len(contracts), batch_size):
        batch = contracts[i:i + batch_size]
        batch_result = await asyncio.wait_for(
          self.ib.qualifyContractsAsync(*batch),
          timeout=self.config.ib_request_timeout,
        )
        if batch_result:
          qualified_contracts.extend([c for c in batch_result if c is not None])
      
      if qualified_contracts is None or len(qualified_contracts) == 0:
        raise Exception("No qualified contracts found")

      # Fetch contract timezones for converting timestamps to local time
      timezone_mapping: dict[int, str] = {}
      try:
        for contract in qualified_contracts:
          try:
            contract_details = await asyncio.wait_for(
              self.ib.reqContractDetailsAsync(contract),
              timeout=self.config.ib_request_timeout,
            )
            if contract_details and contract_details[0]:
              tz = contract_details[0].timeZoneId
              logger.debug(f"Contract {contract.localSymbol} timezone: {tz} (conId={contract.conId})")
              if tz:
                timezone_mapping[contract.conId] = tz
          except Exception as tz_err:
            logger.debug(f"Could not get timezone for {contract.localSymbol}: {tz_err}")
      except Exception as e:
        logger.debug(f"Error fetching contract timezones: {e}")

      # Determine market data type based on subscription type.
      #
      # "delayed" selects DELAYED_FROZEN rather than streaming DELAYED: an
      # account without an API streaming subscription is rejected on LIVE
      # (10089/10168/354 "requires additional subscription for API"), and
      # streaming DELAYED serves only a close-only 10167/10091 fallback (plus
      # 2187 once generic ticks are requested) -- stocks come back silent and
      # options render stale closing prices. The frozen farm serves full
      # bid/ask/last/close and option greeks from the snapshot entitlements
      # those accounts do hold.
      if subscription_type.lower() == "realtime":
        market_data_type = LIVE
      else:
        market_data_type = DELAYED_FROZEN
      self.ib.reqMarketDataType(market_data_type)

      # Request market data - use snapshot mode for fast one-time data, otherwise streaming
      generic_tick_list = "221,165,106,104,100,101"
      
      if snapshot:
        # Fast snapshot mode - use reqTickersAsync which waits for tickSnapshotEnd
        # This avoids the cached Ticker stale data issue (ib_async#223)
        # reqTickersAsync handles subscription lifecycle internally
        try:
          tickers = await asyncio.wait_for(
            self.ib.reqTickersAsync(*qualified_contracts, regulatorySnapshot=False),
            timeout=self.config.ib_request_timeout,
          )
        except asyncio.TimeoutError:
          logger.warning(f"Timeout waiting for snapshot data after {self.config.ib_request_timeout}s")
          tickers = []
        result = self._process_tickers(tickers, timezone_mapping)
      else:
        # Streaming mode - wait for data to stabilize
        #
        # IBKR answers a contract it will never quote with a terminal
        # *error event* (_TERMINAL_MARKET_DATA_ERRORS: 200 "no security
        # definition", 10089/10091 "requires additional subscription") well
        # inside the wait window, and such a ticker never fills. Requiring
        # every ticker to have `time` therefore made each chunk containing one
        # dead contract pay the full timeout even though the healthy ones were
        # ready in ~2s. Reject the errored contracts up front and let the ones
        # IBKR did accept decide when the wait is over; a rejected ticker that
        # does fill is still returned, since processing keeps only tickers
        # with a real quote.
        rejected: set[int] = set()
        index_by_contract = {id(c): i for i, c in enumerate(qualified_contracts)}
        tickers = []

        def _on_error(reqId, errorCode, errorString, contract):
            # These errors are only terminal under LIVE: an account without
            # API streaming is rejected and never quoted. The frozen farm
            # (DELAYED_FROZEN) answers the same contracts with the same
            # 10089/354/10091/10168 errors *and* delivers the snapshot
            # seconds later, so rejecting on them would cut the wait off
            # mid-burst and return partial quotes (time but no bid/ask, or
            # last/volume without greeks). Under DELAYED_FROZEN a truly
            # dead contract stays silent and is released by the per-ticker
            # no-data deadline instead.
            if market_data_type != LIVE:
                return
            if errorCode not in _TERMINAL_MARKET_DATA_ERRORS:
                return
            idx = index_by_contract.get(id(contract)) if contract is not None else None
            if idx is not None:
                rejected.add(idx)

        self.ib.errorEvent += _on_error
        try:
            tickers = [self.ib.reqMktData(contract, genericTickList=generic_tick_list) for contract in qualified_contracts]

            result = []
            # Wait until all tickers have data and have stabilized (no changes for 2 cycles)
            timeout = self.config.ib_request_timeout
            interval = 0.5
            # ...or, when ib_md_quiesce_cycles is enabled, until the quotes stop
            # arriving: a contract IBKR accepted but will never quote sends
            # nothing at all, so "wait for every ticker" always costs the full
            # timeout. Off by default -- see the config note for why a short
            # window truncates slow-but-alive streams.
            quiesce_cycles = getattr(self.config, "ib_md_quiesce_cycles", 0) or 0
            # Per-ticker no-data deadline: a ticker that has sent nothing for
            # this long is a phantom -- reqMktData accepted it, but the account
            # has no entitlement or the contract is delisted, so IBKR never
            # quotes it and sends no error event. Only a deadline stops it from
            # holding the whole batch for the full ib_request_timeout.
            dead_ticker_seconds = float(getattr(self.config, "ib_md_dead_ticker_seconds", 8) or 0)
            dead_cycles = int(dead_ticker_seconds / interval) if dead_ticker_seconds > 0 else 0
            loop = asyncio.get_event_loop()
            start = loop.time()
            
            def _get_ticker_snapshot(ticker):
                """Get a snapshot of all comparable fields for change detection."""
                return self._get_ticker_fields(ticker)
            
            # Track consecutive cycles with no changes
            stable_cycles = 0
            prev_snapshot = None
            ready = False
            # Track when the number of tickers holding data last grew, so a
            # stalled batch can be cut short instead of running out the clock.
            # Only the *count* is watched: during active trading the quotes that
            # did arrive keep ticking, so demanding they sit still would never
            # settle -- and the timeout path below already returns whatever is
            # current, mid-tick included.
            cycle = 0
            filled_count = -1
            last_growth = 0
            
            while not ready:
                await asyncio.sleep(interval)
                cycle += 1
                
                # Only the contracts IBKR has not rejected hold up the wait.
                waiting = [t for i, t in enumerate(tickers) if i not in rejected]
                if not waiting:
                    # Nothing left to wait for: every contract was rejected.
                    with_data = [t for t in tickers if _has_quote(t)]
                    rejected_tickers = [tickers[i] for i in sorted(rejected)]
                    logger.info(
                        f"All {len(tickers)} ticker(s) rejected by the gateway "
                        f"({_describe_tickers(rejected_tickers)}); "
                        f"returning {len(with_data)} quote(s)"
                    )
                    if with_data:
                        result = self._process_tickers(with_data, timezone_mapping)
                    break
                
                # Check if all tickers have a real quote
                all_have_quote = all(_has_quote(ticker) for ticker in waiting)
                have_quote_count = sum(1 for ticker in waiting if _has_quote(ticker))
                if have_quote_count != filled_count:
                    filled_count = have_quote_count
                    last_growth = cycle
                
                if quiesce_cycles and have_quote_count and (cycle - last_growth) >= quiesce_cycles:
                    # The quotes stopped arriving while some tickers are still
                    # empty: those are never going to fill. Take what we have.
                    silent = [t for t in waiting if not _has_quote(t)]
                    logger.info(
                        f"Market data went quiet after {have_quote_count}/{len(waiting)} "
                        f"ticker(s) ({cycle - last_growth} cycle(s) with no new quote, "
                        f"{len(rejected)} rejected); stopping the wait early"
                        + (f"; no data for {_describe_tickers(silent)}" if silent else "")
                    )
                    ready = True
                    break

                # Phantom check: tickers that sent no real quote at all while
                # the batch reached its deadline. Tickers that did send data
                # are never dropped -- only the silent ones are released, so a
                # merely-slow leg still has the full wait.
                if dead_cycles and cycle >= dead_cycles:
                    silent = [t for t in waiting if not _has_quote(t)]
                    if silent:
                        with_data = [t for t in tickers if _has_quote(t)]
                        logger.info(
                            f"{len(silent)} ticker(s) sent no data for "
                            f"{dead_ticker_seconds:g}s "
                            f"({_describe_tickers(silent)}); proceeding with "
                            f"{len(with_data)}/{len(tickers)} quote(s)"
                        )
                        if with_data:
                            result = self._process_tickers(with_data, timezone_mapping)
                        break

                if all_have_quote:
                    # Check for changes since last iteration
                    curr_snapshot = tuple(_get_ticker_snapshot(t) for t in waiting)
                    
                    if prev_snapshot is not None and curr_snapshot == prev_snapshot:
                        stable_cycles += 1
                    else:
                        stable_cycles = 0  # Reset if data changed
                    
                    prev_snapshot = curr_snapshot
                    
                    # Ready if data is stable for 2 consecutive cycles
                    if stable_cycles >= 2:
                        ready = True
                else:
                    # Reset stability tracking if any ticker loses its quote
                    stable_cycles = 0
                    prev_snapshot = None
                
                # Check timeout
                elapsed = loop.time() - start
                if elapsed >= timeout:
                    missing = [t for t in tickers if not _has_quote(t)]
                    logger.warning(
                        f"Timeout waiting for market data after {elapsed:.1f}s for "
                        f"{len(tickers)} tickers"
                        + (f"; no data for {_describe_tickers(missing)}" if missing else "")
                    )
                    # Still proceed if we have data, even if not fully stable
                    if all_have_quote:
                        logger.info(f"Proceeding with {len(tickers)} tickers despite timeout")
                        ready = True
                    else:
                        # Some tickers never got data (an expired contract IBKR
                        # can no longer define, or a leg without a market-data
                        # subscription). Return the ones that did instead of
                        # dropping the whole batch: the caller asked for many
                        # contracts and one dead contract must not blank every
                        # quote in the chunk.
                        with_data = [t for t in tickers if _has_quote(t)]
                        if with_data:
                            logger.info(f"Proceeding with {len(with_data)}/{len(tickers)} tickers despite timeout")
                            result = self._process_tickers(with_data, timezone_mapping)
                        break

            # Process tickers
            if ready:
              filled = [t for t in tickers if _has_quote(t)]
              if filled:
                result = self._process_tickers(filled, timezone_mapping)

        finally:
            self.ib.errorEvent -= _on_error

            # Cancel all streaming subscriptions
            for contract in qualified_contracts:
                self.ib.cancelMktData(contract)

            # Optionally clear tickers list if you no longer need it
            tickers.clear()

      result_dict = [ticker.model_dump() for ticker in result]

    except Exception as e:
      logger.error("Error getting tickers: {}", str(e))
      raise
    else:
      return result_dict

  async def get_and_filter_options(
      self,
      underlying_symbol: str,
      underlying_sec_type: str,
      underlying_con_id: int,
      exchange: str | None = None,
      filters: dict | None = None,
      criteria: dict | None = None,
    ) -> list[dict]:
    """Get and filter option chain based on market data criteria.

    Args:
      underlying_symbol: Symbol of the underlying contract.
      underlying_sec_type: Security type of the underlying contract.
      underlying_con_id: ConID of the underlying contract.
      filters: Dictionary of filters to apply to the options chain,
      you must specify at least one filter to reduce the number of options in the chain,
      you must specify expirations, you can specify trading_class, strikes, and rights.
        - trading_class: List of trading classes to filter by.
        - expirations: List of expirations to filter by.
        - strikes: List of strikes to filter by.
        - rights: List of rights to filter by.
      criteria: Dictionary of criteria to match:
        - min_delta: Minimum delta value (float)
        - max_delta: Maximum delta value (float)

    Returns:
      List of dictionaries containing filtered option details and market data

    """
    try:
      await self._connect()  # Connect once for both operations

      # Get options chain
      options_chain = await self.contract_client.get_options_chain(
        underlying_symbol,
        underlying_sec_type,
        underlying_con_id,
        exchange=exchange,
        filters=filters,
      )
      options_chain_df = pd.DataFrame(options_chain)

      # Get market data for all options
      if options_chain_df.empty:
        logger.warning("Empty options chain")
        return []
      contract_ids = options_chain_df["con_id"].tolist()
      market_data = await self.get_tickers(
        symbol=underlying_symbol,
        sec_type=underlying_sec_type,
        exchange="",
        currency="",
        contract_ids=contract_ids
      )

      if not market_data:
        logger.warning("No market data available for options")
        return []

      # Convert to DataFrame for filtering
      market_data_df = pd.DataFrame(market_data)

      # Apply criteria filters
      filtered_data = market_data_df.copy()

      # Apply delta range if specified
      if criteria and ("min_delta" in criteria or "max_delta" in criteria):
        # Filter out rows with missing greeks data first
        filtered_data = filtered_data[
          filtered_data["greeks"].apply(
            lambda x: bool(x and x.get("delta") is not None),
          )
        ]

        # Apply delta filters
        filtered_data = filtered_data[
          filtered_data["greeks"].apply(
            lambda x: (
              ("min_delta" not in criteria or
                x["delta"] >= criteria["min_delta"]) and
              ("max_delta" not in criteria or
                x["delta"] <= criteria["max_delta"])
            ),
          )
        ]

      if filtered_data.empty:
        logger.warning("No options found matching the criteria")
        return []

      # Convert filtered DataFrame to list of Pydantic models
      filtered_tickers = []
      for _, row in filtered_data.iterrows():
        ticker_kwargs = {
          "contract_id": row["contract_id"],
          "symbol": row["symbol"],
          "sec_type": row["sec_type"],
          "last": row["last"] if pd.notna(row["last"]) else None,
          "close": row["close"] if pd.notna(row["close"]) else None,
          "bid": row["bid"] if pd.notna(row["bid"]) else None,
          "ask": row["ask"] if pd.notna(row["ask"]) else None,
          "bid_size": row["bid_size"] if pd.notna(row.get("bid_size")) else None,
          "ask_size": row["ask_size"] if pd.notna(row.get("ask_size")) else None,
          "high": row["high"] if pd.notna(row["high"]) else None,
          "low": row["low"] if pd.notna(row["low"]) else None,
          "volume": row["volume"] if pd.notna(row["volume"]) else None,
          "mark": row["mark"] if pd.notna(row.get("mark")) else None,
          "high_52_week": row["high_52_week"] if pd.notna(row.get("high_52_week")) else None,
          "low_52_week": row["low_52_week"] if pd.notna(row.get("low_52_week")) else None,
          "open_interest": row["open_interest"] if pd.notna(row.get("open_interest")) else None,
          "greeks": row["greeks"],
        }
        # Only add timestamp if it exists and is not None
        if pd.notna(row.get("timestamp")):
          ticker_kwargs["timestamp"] = row["timestamp"]
        # Only add market_data_type if it exists and is not None
        if pd.notna(row.get("market_data_type")):
          ticker_kwargs["market_data_type"] = row["market_data_type"]
        if pd.notna(row.get("last_trade_time")):
          ticker_kwargs["last_trade_time"] = row["last_trade_time"]
        else:
          ticker_kwargs["last_trade_time"] = None
        ticker_data = MarketData(**ticker_kwargs)
        filtered_tickers.append(ticker_data)

      # Return as list of dictionaries
      return [ticker.model_dump() for ticker in filtered_tickers]

    except Exception as e:
      logger.error("Error filtering options: {}", str(e))
      raise

  async def get_historical_data(
      self,
      symbol: str | None = None,
      contract_id: int | None = None,
      sec_type: str = "STK",
      exchange: str = "SMART",
      currency: str = "USD",
      duration: str = "1 D",
      bar_size: str = "1 min",
      what_to_show: str = "TRADES",
      use_rth: bool = True,
      end_date: str | None = None
    ) -> list[BarData]:
    """Get historical market data.
    
    Args:
      symbol: Symbol to get data for (optional if contract_id is provided)
      contract_id: Contract ID to get data for (optional if symbol is provided).
        Use this for better performance as it avoids symbol lookup.
      sec_type: Security type (default: STK) - used with symbol
      exchange: Exchange (default: SMART) - used with symbol
      currency: Currency (default: USD)
      duration: Duration string (e.g., '1 D', '1 W', '1 M')
      bar_size: Bar size (e.g., '1 min', '5 mins', '1 hour', '1 day')
      what_to_show: What to show (TRADES, MIDPOINT, BID, ASK)
      use_rth: Use regular trading hours only
      end_date: End date/time for historical data (default: '' = now).
        Supported formats:
        - Date only: 'YYYYMMDD' (e.g., '20260223') - will be converted to 'YYYYMMDD HH:MM:SS {timezone}' using the contract's liquidHours
        - Date with time: 'YYYYMMDD HH:MM:SS' (e.g., '20260223 15:30:00')
        - Date with time and timezone: 'YYYYMMDD HH:MM:SS Timezone' (e.g., '20260223 15:30:00 US/Eastern')
        
      Note:
        When using date-only format, the closing time is determined from the contract's
        liquidHours field. If liquidHours is not available, defaults to 15:59:00 US/Eastern.
        
    Note:
      Either 'symbol' or 'contract_id' must be provided, but not both.
      Using 'contract_id' is recommended as it's more efficient.
      
    Returns:
      List of historical bar data
      
    Raises:
      Exception: If contract qualification fails or historical data cannot be retrieved
    """
    await self._connect()
    
    try:
      # Create contract - either from contract_id or from symbol details
      if contract_id:
        # Use contract ID directly
        ib_contract = Contract(conId=contract_id)
        logger.debug(f"Creating contract from contract_id: {contract_id}")
      else:
        # Create contract from symbol details
        ib_contract = Contract()
        ib_contract.symbol = symbol.upper()  # Ensure symbol is uppercase
        ib_contract.secType = sec_type.upper()  # Ensure security type is uppercase
        ib_contract.exchange = exchange.upper()  # Ensure exchange is uppercase
        ib_contract.currency = currency.upper()  # Ensure currency is uppercase
        logger.debug(f"Creating contract from symbol: {symbol}")
      
      logger.debug(f"Qualifying contract: {ib_contract}")
      
      qualified_contracts = await asyncio.wait_for(
        self.ib.qualifyContractsAsync(ib_contract),
        timeout=self.config.ib_request_timeout,
      )
      
      if qualified_contracts is None or not qualified_contracts or not qualified_contracts[0]:
        if contract_id:
          raise ValueError(f"No contract found for contract_id {contract_id}")
        else:
          raise ValueError(f"No contract found for {symbol} (type: {sec_type}, exchange: {exchange}, currency: {currency})")
      
      ib_contract = qualified_contracts[0]
      logger.debug(f"Qualified contract: {ib_contract}")
      
      # Get timezone and liquid hours for the contract
      contract_timezone = None
      liquid_hours = None
      if end_date:
        try:
          contract_details = await self.ib.reqContractDetailsAsync(ib_contract)
          if contract_details and contract_details[0]:
            contract_timezone = contract_details[0].timeZoneId
            liquid_hours = contract_details[0].liquidHours
            logger.debug(f"Contract timezone: {contract_timezone}, liquidHours: {liquid_hours}")
        except Exception as tz_error:
          logger.warning(f"Could not get contract timezone: {tz_error}")
      try:
        # Request historical data
        logger.debug(f"Requesting historical data for {ib_contract.symbol} ({ib_contract.secType})...")
        
        # Format end_date with timezone if provided
        if end_date:
          # If end_date already has time component (space or dash), use as-is
          if ' ' in end_date or '-' in end_date:
            end_date_time = end_date
          else:
            # Add time and timezone - get closing time from liquidHours
            close_time = self._get_session_close(liquid_hours, end_date) if liquid_hours else None
            
            if close_time:
              # Format: HHMM -> HH:MM:SS
              if len(close_time) == 4:
                close_time = f"{close_time[:2]}:{close_time[2:]}:00"
              if contract_timezone:
                end_date_time = f"{end_date} {close_time} {contract_timezone}"
              else:
                end_date_time = f"{end_date} {close_time} US/Eastern"
            else:
              # Fallback to default close time if liquidHours not available
              if contract_timezone:
                end_date_time = f"{end_date} 15:59:00 {contract_timezone}"
              else:
                end_date_time = f"{end_date} 15:59:00 US/Eastern"
        else:
          end_date_time = ''
        
        logger.info(f"Historical request: endDateTime='{end_date_time}', durationStr='{duration}', barSizeSetting='{bar_size}'")
        
        bars = await self.ib.reqHistoricalDataAsync(
          contract=ib_contract,
          endDateTime=end_date_time,
          durationStr=duration,
          barSizeSetting=bar_size,
          whatToShow=what_to_show,
          useRTH=use_rth,
          timeout=self.config.ib_request_timeout
        )
        
        if not bars:
          logger.warning(f"No historical data returned for {ib_contract.symbol} (type: {ib_contract.secType})")
          return []
        
        logger.debug(f"Received {len(bars)} bars of historical data for {ib_contract.symbol}")
        
        return [
          BarData(
            date=bar.date.isoformat() if hasattr(bar.date, 'isoformat') else str(bar.date),
            open=float(bar.open) if bar.open is not None else None,
            high=float(bar.high) if bar.high is not None else None,
            low=float(bar.low) if bar.low is not None else None,
            close=float(bar.close) if bar.close is not None else None,
            volume=int(bar.volume) if bar.volume is not None else 0,
            wap=float(bar.wap) if hasattr(bar, 'wap') and bar.wap is not None else None,
            count=int(bar.barCount) if hasattr(bar, 'barCount') and bar.barCount is not None else None
          )
          for bar in bars
        ]
        
      except Exception as hist_error:
        error_msg = f"Failed to get historical data for {ib_contract.symbol} (type: {ib_contract.secType}): {type(hist_error).__name__}: {hist_error}"
        logger.error(error_msg)
        raise Exception(error_msg) from hist_error
      
    except Exception as e:
      logger.error(f"Historical data error for symbol={symbol}, contract_id={contract_id}: {type(e).__name__}: {e}", exc_info=True)
      raise Exception(f"Historical data error: {type(e).__name__}: {e}")

