"""The Modern Milkman calendar platform."""

import asyncio
from datetime import date, datetime, timedelta
import hashlib
import json
import logging
import uuid

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import (
    EventStateChangedData,
    async_track_state_change_event,
)
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_COORDINATOR,
    CONF_CALENDARS,
    CONF_DELIVERYDATE,
    CONF_NEXT_DELIVERY,
    CONF_UNKNOWN,
    DOMAIN,
)
from .coordinator import TMMCoordinator

_LOGGER = logging.getLogger(__name__)


def _is_calendar_available(hass: HomeAssistant, calendar_id: str) -> bool:
    """Return True if the external calendar entity exists and is not unavailable.

    At startup the entity registry restores registered entities as ``unavailable``
    until their owning integration (e.g. ``local_calendar``) has finished loading,
    so calling calendar services against them would log a warning and fail.
    """
    state = hass.states.get(calendar_id)
    return state is not None and state.state != STATE_UNAVAILABLE


def _get_next_delivery_event(coordinator_data: dict) -> CalendarEvent | None:
    """Return the next delivery CalendarEvent from coordinator data, or None."""
    if not coordinator_data:
        return None
    next_delivery = coordinator_data.get(CONF_NEXT_DELIVERY)
    if next_delivery is None or next_delivery == CONF_UNKNOWN:
        return None
    delivery_date_str = next_delivery.get(CONF_DELIVERYDATE)
    if not delivery_date_str:
        return None
    try:
        delivery_date = datetime.fromisoformat(delivery_date_str).date()
    except ValueError:
        return None
    if delivery_date < datetime.today().date():
        return None
    return CalendarEvent(delivery_date, delivery_date, "Milkround")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up sensors from a config entry created in the integrations UI."""
    config = hass.data[DOMAIN][entry.entry_id]
    # Update our config to include new repos and remove those that have been removed.
    if entry.options:
        config.update(entry.options)

    calendars = entry.data[CONF_CALENDARS]
    external_calendars = [
        calendar_id for calendar_id in calendars if calendar_id != "None"
    ]

    coordinator = hass.data[DOMAIN][entry.entry_id][CONF_COORDINATOR]
    calendar_update_lock = asyncio.Lock()

    sensors = [TMMCalendarSensor(coordinator, entry.title)]

    async def _async_sync_calendar(calendar_id: str) -> None:
        """Push the latest delivery event to a single external calendar."""
        event = _get_next_delivery_event(coordinator.data)
        if event is None:
            return
        if not _is_calendar_available(hass, calendar_id):
            _LOGGER.debug(
                "Calendar %s is not available yet; deferring delivery sync",
                calendar_id,
            )
            return
        await add_to_calendar(hass, calendar_id, event, entry, calendar_update_lock)

    async def _async_update_external_calendars() -> None:
        """Update external calendars with the latest delivery event."""
        for calendar_id in external_calendars:
            await _async_sync_calendar(calendar_id)

    await _async_update_external_calendars()

    if "None" in calendars:
        async_add_entities(sensors, update_before_add=True)

    @callback
    def _handle_coordinator_update() -> None:
        hass.async_create_task(_async_update_external_calendars())

    entry.async_on_unload(coordinator.async_add_listener(_handle_coordinator_update))

    if external_calendars:

        @callback
        def _handle_calendar_state_change(
            state_event: Event[EventStateChangedData],
        ) -> None:
            """Sync once an external calendar becomes available (e.g. after startup)."""
            old_state = state_event.data["old_state"]
            new_state = state_event.data["new_state"]
            if new_state is None or new_state.state == STATE_UNAVAILABLE:
                return
            if old_state is not None and old_state.state != STATE_UNAVAILABLE:
                return
            hass.async_create_task(_async_sync_calendar(new_state.entity_id))

        entry.async_on_unload(
            async_track_state_change_event(
                hass, external_calendars, _handle_calendar_state_change
            )
        )


async def create_event(hass: HomeAssistant, service_data):
    """Create calendar event."""
    try:
        await hass.services.async_call(
            "calendar",
            "create_event",
            service_data,
            blocking=True,
            return_response=True,
        )
    except (ServiceValidationError, HomeAssistantError):
        await hass.services.async_call(
            "calendar",
            "create_event",
            service_data,
            blocking=True,
        )


class DateTimeEncoder(json.JSONEncoder):
    """Encode date time object."""

    def default(self, o):
        """Encode date time object."""
        if isinstance(o, (datetime, date)):
            return o.isoformat()
        return super().default(o)


def generate_uuid_from_json(json_obj):
    """Generate a UUID from a JSON object."""

    json_string = json.dumps(json_obj, cls=DateTimeEncoder, sort_keys=True)

    sha1_hash = hashlib.sha1(json_string.encode("utf-8")).digest()

    return str(uuid.UUID(bytes=sha1_hash[:16]))


async def get_event_uid(hass: HomeAssistant, service_data) -> str | None:
    """Fetch the created event by matching with details in service_data."""
    entity_id = service_data.get("entity_id")
    start_time = service_data.get("start_date")
    end_time = service_data.get("end_date")

    try:
        events = await hass.services.async_call(
            "calendar",
            "get_events",
            {
                "entity_id": entity_id,
                "start_date_time": f"{start_time}T00:00:00+0000",
                "end_date_time": f"{start_time + timedelta(days=1)}T00:00:00+0000",
            },
            return_response=True,
            blocking=True,
        )
    except (ServiceValidationError, HomeAssistantError):
        events = None

    if events is not None and entity_id in events:
        for event in events[entity_id].get("events"):
            if event["summary"] == service_data["summary"]:
                return generate_uuid_from_json(service_data)

    return None


async def add_to_calendar(
    hass: HomeAssistant,
    calendar: str,
    event: CalendarEvent,
    entry: ConfigEntry,
    lock: asyncio.Lock | None = None,
):
    """Add an event to the calendar."""

    if lock is not None:
        async with lock:
            await _add_to_calendar(hass, calendar, event, entry)
        return

    await _add_to_calendar(hass, calendar, event, entry)


async def _add_to_calendar(
    hass: HomeAssistant, calendar: str, event: CalendarEvent, entry: ConfigEntry
) -> None:
    service_data = {
        "entity_id": calendar,
        "start_date": event.start,
        "end_date": event.end,
        "summary": event.summary,
        "description": f"{event.description}",
        "location": f"{event.location}",
    }

    uid = await get_event_uid(hass, service_data)
    uids = list(entry.data.get("uids", []))

    if uid is None:
        await create_event(hass, service_data)
        uid = await get_event_uid(hass, service_data)

    if uid is not None and uid not in uids:
        uids.append(uid)

    if uids != entry.data.get("uids", []):
        updated_data = entry.data.copy()
        updated_data["uids"] = uids
        hass.config_entries.async_update_entry(entry, data=updated_data)


class TMMCalendarSensor(CoordinatorEntity[TMMCoordinator], CalendarEntity):
    """Define The Modern Milkman sensor."""

    def __init__(
        self,
        coordinator: TMMCoordinator,
        name: str,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self.data = coordinator.data.get(CONF_NEXT_DELIVERY)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{DOMAIN}")},
            manufacturer="The Modern Milkman",
            model="Milkround",
            name=name,
            configuration_url="https://github.com/jampez77/TheModernMilkman/",
        )
        self._attr_unique_id = f"{DOMAIN}-calendar".lower()
        self._attr_name = "Deliveries"

    @property
    def available(self) -> bool:
        """Return True if entity is available."""
        return bool(self.coordinator.data) and (self.data != CONF_UNKNOWN)

    @property
    def event(self) -> CalendarEvent | None:
        """Return the next upcoming event."""
        return self.get_event(datetime.today())

    def get_event(self, start_date: datetime) -> CalendarEvent | None:
        """Return calendar event."""

        if self.data == CONF_UNKNOWN:
            return None

        value = datetime.fromisoformat(self.data[CONF_DELIVERYDATE]).date()
        if value >= start_date.date():
            return CalendarEvent(value, value, "Milkround")

        return None

    async def async_get_events(
        self,
        hass: HomeAssistant,
        start_date: datetime,
        end_date: datetime,
    ) -> list[CalendarEvent]:
        """Return calendar events within a datetime range."""
        event = self.get_event(start_date)
        if event is not None and event.start <= end_date.date():
            return [event]

        return []
