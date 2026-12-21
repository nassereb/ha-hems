"""Authorize operator changes to battery control."""

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError


async def async_require_admin(hass: HomeAssistant, context: Context | None) -> None:
    if (
        context is None
        or context.user_id is None
        or context.parent_id is not None
        or (user := await hass.auth.async_get_user(context.user_id)) is None
        or not user.is_admin
    ):
        raise HomeAssistantError(
            "Native control requires a direct Home Assistant administrator action"
        )
