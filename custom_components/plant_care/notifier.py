"""Pushing new feed items to whoever owns the plant, and retracting them.

The feed is a sensor, and a sensor is only read by whoever happens to be
looking. A silent probe found on the dashboard three days later has already
cost the plant, so anything that *appears* in the feed is pushed once, the
moment it appears.

Once, not on every recompute. The feed is rebuilt on every probe reading and
every half hour, and days-since ticks up on each rebuild, so an item is
identified by what it is about — plant, kind, task or fixture — never by its
text. A key that leaves the feed is forgotten, so the same fault coming back is
announced again. The announced set is persisted, because Home Assistant
restarts far more often than a plant is watered and every restart would
otherwise re-send everything still outstanding.

A key that leaves the feed is also retracted from the phone it went to: a
watered plant should not still be asking for water. That is why each item is
its own notification, tagged with its key — one notification covering several
items could not lose one of them. Retraction is the Companion app's
`clear_notification` message, so every action named in the config must reach
Companion apps; any other notify target would show that message as text.

Each item goes to one action: its owner's, or `system_notify` for a fault that
belongs to no plant. The announced set is kept per action, so a missing phone
is retried without the others repeating, and a plant handed to a new owner
reaches them and is retracted from the old one.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.exceptions import ServiceNotFound
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_time_interval

from .const import DOMAIN, RECOMPUTE_INTERVAL, SIGNAL_CARE_UPDATED
from .feed import all_items

if TYPE_CHECKING:
    from . import PlantCareData

_LOGGER = logging.getLogger(__name__)

TITLE = "Plants"

# The Companion app's command for removing the notification with a given tag.
CLEAR_NOTIFICATION = "clear_notification"


def item_key(item: dict[str, Any]) -> str:
    """What an item is about, stable across recomputes.

    `plant` is `None` for a system fault, which stringifies fine — it still
    cannot collide with a real plant, since plant names are slugs.
    """
    subject = item.get("task") or item.get("fixture") or ""
    return f"{item.get('plant')}.{item['kind']}.{subject}"


def item_tag(key: str) -> str:
    """The notification tag for an item: what replaces or retracts it."""
    return f"{DOMAIN}.{key}"


def item_line(item: dict[str, Any]) -> str:
    """One line of the message. The label alone for a care item, the remedy
    alongside it for a fault, because the fault's detail is what says what to
    do about the number."""
    who = item.get("name") or TITLE
    line = f"{who}: {item['label']}"
    if item["kind"] == "care":
        line += f" ({item['days']:.0f} days, every {item['every']})"
    elif item.get("detail"):
        line += f" — {item['detail']}"
    return line


class FeedNotifier:
    """Watches the same sources the outstanding sensor does and pushes the
    difference."""

    def __init__(self, hass: HomeAssistant, data: PlantCareData) -> None:
        self._hass = hass
        self._data = data
        self._announced: dict[str, set[str]] = {}
        self._unsubs: list[Callable[[], None]] = []

    async def async_start(self) -> None:
        self._announced = self._data.event_log.announced()

        self._unsubs.append(
            async_dispatcher_connect(self._hass, SIGNAL_CARE_UPDATED, self._evaluate)
        )
        self._unsubs.append(
            async_track_time_interval(
                self._hass,
                self._handle_interval,
                RECOMPUTE_INTERVAL,
                cancel_on_shutdown=True,
            )
        )
        for coordinator in self._data.coordinators.values():
            self._unsubs.append(coordinator.async_add_listener(self._evaluate))
        for dli in self._data.dli_coordinators.values():
            self._unsubs.append(dli.async_add_listener(self._evaluate))
        for controller in self._data.light_controllers.values():
            self._unsubs.append(controller.async_add_listener(self._evaluate))

        # The notify platform loads alongside this one, so a push during setup
        # would find no service. What is outstanding at boot is announced once
        # Home Assistant is up, which is also when a phone can be reached.
        if self._hass.state is CoreState.running:
            self._evaluate()
        else:
            self._hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED, self._handle_started
            )

    @callback
    def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()

    @callback
    def _handle_started(self, _event) -> None:
        self._evaluate()

    @callback
    def _handle_interval(self, _now) -> None:
        self._evaluate()

    @callback
    def _evaluate(self) -> None:
        """Diff the feed against what has been announced, in the callback.

        The sets are updated here, synchronously, before anything is awaited:
        several sources fire in one burst, and two evaluations that both saw a
        new item before either had recorded it would push it twice.
        """
        current: dict[str, dict[str, dict[str, Any]]] = {}
        for item in all_items(self._data):
            action = self._data.config.owners.route(item.get("owner"))
            current.setdefault(action, {})[item_key(item)] = item

        new = {
            action: [
                item
                for key, item in keyed.items()
                if key not in self._announced.get(action, set())
            ]
            for action, keyed in current.items()
        }
        new = {action: items for action, items in new.items() if items}
        resolved = {
            action: sorted(keys - current.get(action, {}).keys())
            for action, keys in self._announced.items()
        }
        resolved = {action: keys for action, keys in resolved.items() if keys}

        snapshot = {action: set(keyed) for action, keyed in current.items()}
        changed = snapshot != self._announced
        self._announced = snapshot
        if changed:
            self._hass.async_create_task(self._async_push(new, resolved))

    async def _async_push(
        self,
        new: dict[str, list[dict[str, Any]]],
        resolved: dict[str, list[str]],
    ) -> None:
        for action, keys in resolved.items():
            try:
                for key in keys:
                    await self._async_notify(
                        action,
                        {"message": CLEAR_NOTIFICATION, "data": {"tag": item_tag(key)}},
                    )
            except ServiceNotFound:
                # The action was removed since it was told; there is nothing
                # left to retract through.
                _LOGGER.debug("plant_care: cannot retract from missing %s", action)

        for action, items in new.items():
            try:
                for item in items:
                    await self._async_notify(
                        action,
                        {
                            "title": TITLE,
                            "message": item_line(item),
                            # `group` stacks them on Android; iOS groups by app.
                            "data": {"tag": item_tag(item_key(item)), "group": DOMAIN},
                        },
                    )
            except ServiceNotFound:
                # Forget these, for this action only, so the next recompute
                # tries again rather than marking them announced when nobody
                # was told.
                announced = self._announced.get(action, set())
                announced.difference_update(item_key(item) for item in items)
                if not announced:
                    self._announced.pop(action, None)
                _LOGGER.warning(
                    "plant_care: notify action %s does not exist; %d feed item(s) "
                    "not pushed",
                    action,
                    len(items),
                )
        await self._data.event_log.async_set_announced(self._announced)

    async def _async_notify(self, action: str, data: dict[str, Any]) -> None:
        domain, service = action.split(".", 1)
        await self._hass.services.async_call(domain, service, data, blocking=True)
