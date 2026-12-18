"""What the coordinators of both portals share.

Polling that retries sooner after a failure, and a history import that runs
once in the background, resumes where it stopped and backs off when it fails.
What to fetch, and how to store it, is each portal's own.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from datetime import date, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import ApiError, AuthenticationError, FirstEnergyError
from .const import (
    BACKFILL_FAILURES_BEFORE_ISSUE,
    BACKFILL_MAX_SKIPPED_POLLS,
    CONF_BACKFILL_CURSOR,
    CONF_BACKFILL_DONE,
    CONF_INCLUDE_GST,
    DOMAIN,
    RETRY_INTERVAL,
    UPDATE_INTERVAL,
)
from .domain import Invoice

_LOGGER = logging.getLogger(__name__)


def next_unpaid(invoices: Sequence[Invoice]) -> Invoice | None:
    """The unpaid invoice due soonest."""
    unpaid = [i for i in invoices if not i.is_paid and i.due_date]
    return min(unpaid, key=lambda i: i.due_date or date.max) if unpaid else None


async def async_call_api[T](awaitable: Awaitable[T]) -> T:
    """Translate client errors into the outcomes Home Assistant expects."""
    try:
        return await awaitable
    except AuthenticationError as err:
        # Only raised after a retry with freshly minted tokens also failed,
        # so this really is the password rather than an expired session.
        raise ConfigEntryAuthFailed(
            "1st Energy rejected the stored credentials") from err
    except ApiError as err:
        raise UpdateFailed(f"1st Energy API returned HTTP {err.status}") from err
    except FirstEnergyError as err:
        raise UpdateFailed(str(err)) from err


class PortalCoordinator[DataT](DataUpdateCoordinator[DataT]):
    """Polls an account and keeps the Energy dashboard fed."""

    config_entry: ConfigEntry

    # The repair raised when imports keep failing, by its translation key.
    failing_issue = "backfill_failing"

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, name: str) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=name,
            update_interval=UPDATE_INTERVAL,
            config_entry=entry,
        )
        # How long to wait after the next failed poll. See RETRY_INTERVAL.
        self._retry_interval = RETRY_INTERVAL
        self._backfill_failures = 0
        self._backfill_polls_to_skip = 0

    @property
    def include_gst(self) -> bool:
        """Whether costs and prices are stored and shown with GST added."""
        return bool(self.config_entry.options.get(CONF_INCLUDE_GST, False))

    async def _async_poll(self) -> DataT:
        """Fetch what the sensors show, and start any import."""
        raise NotImplementedError

    async def _async_update_data(self) -> DataT:
        try:
            data = await self._async_poll()
        except UpdateFailed:
            # Polls are far apart, so try again sooner, backing off while
            # the outage lasts. An auth failure is not retried at all: Home
            # Assistant stops polling until the password is entered again.
            self.update_interval = self._retry_interval
            self._retry_interval = min(self._retry_interval * 2, UPDATE_INTERVAL)
            raise
        self.update_interval = UPDATE_INTERVAL
        self._retry_interval = RETRY_INTERVAL
        return data

    # ------------------------------------------------------------- backfill

    def _backfill_due(self) -> bool:
        """Whether to run the history import now. Counts down the backoff."""
        if self.config_entry.data.get(CONF_BACKFILL_DONE):
            return False
        if self._backfill_polls_to_skip > 0:
            self._backfill_polls_to_skip -= 1
            return False
        return True

    async def _async_run_backfill(
        self, meter_id: str, walk: Callable[[], Coroutine[Any, Any, int]]
    ) -> None:
        """Run `walk`, which imports the history and returns the hours written.

        Deliberately not part of `_async_update_data`. A full history walk is
        many sequential requests against a rate-limit-shy endpoint; running it
        inside the update would block setup past Home Assistant's timeout and
        leave the integration looking broken while it worked perfectly.

        `walk` saves its place with `_save_backfill_cursor` as it goes, so a
        failure keeps what was already imported and the next attempt resumes
        where this one stopped.
        """
        try:
            hours = await walk()
        except asyncio.CancelledError:
            raise
        except AuthenticationError:
            # Nothing here can raise into the coordinator's own error
            # handling, so the re-auth flow has to be started directly.
            _LOGGER.warning("Backfill for %s needs the password again", meter_id)
            self.config_entry.async_start_reauth(self.hass)
            return
        except Exception as err:  # any failure is retried on a later poll
            self._backfill_failed(meter_id, err)
            return

        self._import_worked()
        self._update_entry_data({CONF_BACKFILL_DONE: True}, remove=(CONF_BACKFILL_CURSOR,))
        _LOGGER.info("Backfill complete for NMI %s: %d hourly buckets", meter_id, hours)

    @property
    def _backfill_cursor(self) -> date | None:
        """First day an interrupted history import has not stored yet."""
        cursor = self.config_entry.data.get(CONF_BACKFILL_CURSOR)
        return date.fromisoformat(cursor) if cursor else None

    def _save_backfill_cursor(self, last_imported: date) -> None:
        following = last_imported + timedelta(days=1)
        if (cursor := self._backfill_cursor) is None or following > cursor:
            # An attempt that got further isn't one more failure in a row,
            # even if it then stops. A long history may take several.
            self._import_worked()
        self._update_entry_data({CONF_BACKFILL_CURSOR: following.isoformat()})

    @property
    def _backfill_issue_id(self) -> str:
        return f"backfill_failing_{self.config_entry.entry_id}"

    def _import_worked(self) -> None:
        self._backfill_failures = 0
        ir.async_delete_issue(self.hass, DOMAIN, self._backfill_issue_id)

    def _import_failed(self, meter_id: str, err: Exception) -> None:
        """Count a failure, and tell the user once it is clearly not going away."""
        self._backfill_failures += 1
        if self._backfill_failures >= BACKFILL_FAILURES_BEFORE_ISSUE:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._backfill_issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=self.failing_issue,
                translation_placeholders={
                    "nmi": meter_id,
                    "attempts": str(self._backfill_failures),
                    "error": str(err) or type(err).__name__,
                },
            )

    def _backfill_failed(self, meter_id: str, err: Exception) -> None:
        """Back off from the history import.

        Not fatal: each poll keeps the recent days current, and the next
        attempt resumes from the saved cursor rather than the start.
        """
        self._import_failed(meter_id, err)
        self._backfill_polls_to_skip = min(
            2 ** (self._backfill_failures - 1), BACKFILL_MAX_SKIPPED_POLLS
        )
        _LOGGER.warning(
            "Backfill for %s did not complete (attempt %d), retrying in %d polls: %s",
            meter_id, self._backfill_failures, self._backfill_polls_to_skip + 1, err,
            # A fault in this code, not in the portal's answer, needs its traceback.
            exc_info=None if isinstance(err, FirstEnergyError) else err,
        )

    def _update_entry_data(
        self, values: dict[str, Any], *, remove: tuple[str, ...] = ()
    ) -> None:
        data = {**self.config_entry.data, **values}
        for key in remove:
            data.pop(key, None)
        self.hass.config_entries.async_update_entry(self.config_entry, data=data)
