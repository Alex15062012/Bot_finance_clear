from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.admin_access import is_bot_admin
from app.db.models import UserState
from app.db.models.channel_welcome import ChannelWelcome
from app.max_api.client import MaxApiError, callback_button, inline_keyboard
from app.max_api.types import extract_message_id, extract_user, sent_message_mid
from app.scenarios.base import Scenario, ScenarioContext

logger = logging.getLogger(__name__)

# Два одинаковых user_added подряд не публикуют второе приветствие.
_REPEAT_GUARD = timedelta(minutes=2)
REMOVE_BUTTON_TEXT = "Убрать из канала"
REMOVE_PAYLOAD = "welcome_remove"


class NewSubscriberScenario(Scenario):
    code = "new_subscriber"

    async def handle(self, ctx: ScenarioContext) -> bool:
        update = ctx.update
        if update.get("update_type") == "message_callback":
            return await remove_channel_welcome_by_admin(ctx)
        if update.get("update_type") != "user_added":
            return False

        chat_id = update.get("chat_id")
        if not await _is_tracked_membership(ctx, chat_id):
            logger.info("Skip user_added outside tracked chats chat_id=%s", chat_id)
            return True

        user_data = extract_user(update)
        if not user_data or user_data.get("is_bot"):
            return True

        platform_user_id = int(user_data["user_id"])
        user, created = await ctx.users.get_or_create(
            platform_user_id,
            name=user_data.get("name") or user_data.get("first_name"),
            username=user_data.get("username"),
            source="channel_subscribe",
        )
        if created:
            await ctx.events.track(
                "user_registered",
                user_id=user.id,
                platform_user_id=platform_user_id,
            )

        await ctx.events.track(
            "new_subscriber",
            user_id=user.id,
            platform_user_id=platform_user_id,
            payload={"chat_id": chat_id},
        )
        user.subscribed_at = user.subscribed_at or datetime.now(timezone.utc)
        kind = await _membership_kind(ctx, chat_id)
        nick = _subscriber_nick(user_data, user)

        if kind == "channel":
            previous = await _open_channel_welcome(ctx, platform_user_id, int(chat_id))
            if previous is not None and _welcome_is_fresh(previous):
                logger.info(
                    "Channel welcome already posted user=%s chat_id=%s",
                    platform_user_id,
                    chat_id,
                )
                return True
            await post_channel_welcome(ctx, user, platform_user_id, int(chat_id), nick)
            return True

        if user.welcome_sent:
            logger.info("Welcome already sent for user %s", platform_user_id)
            return True

        await deliver_materials_offer(ctx, user, platform_user_id, nick=nick)
        return True


def _subscriber_nick(user_data: dict, user) -> str:
    username = str(user_data.get("username") or user.username or "").strip().lstrip("@")
    if username:
        return f"@{username}"
    name = str(
        user_data.get("name") or user_data.get("first_name") or user.name or ""
    ).strip()
    return name or "друг"


async def post_channel_welcome(
    ctx: ScenarioContext,
    user,
    platform_user_id: int,
    chat_id: int,
    nick: str,
) -> bool:
    """Публикует приветствие в канале с кнопкой перехода в бота."""
    result = await ctx.messaging.safe_send_templated(
        platform_user_id,
        "new_subscriber_welcome",
        variables={"name": nick, "first_name": nick},
        button_codes=["useful_materials"],
        chat_id=chat_id,
    )
    if not result:
        logger.error(
            "Channel welcome not posted user=%s chat_id=%s",
            platform_user_id,
            chat_id,
        )
        return False

    message_id = sent_message_mid(result)
    if message_id:
        ctx.session.add(
            ChannelWelcome(
                platform_user_id=platform_user_id,
                platform_chat_id=chat_id,
                message_id=message_id,
            )
        )
    else:
        logger.error(
            "Channel welcome has no message id user=%s chat_id=%s",
            platform_user_id,
            chat_id,
        )

    user.welcome_sent = True
    user.welcome_sent_at = datetime.now(timezone.utc)
    user.welcome_message_id = message_id
    if user.state in {
        UserState.NEW_SUBSCRIBER.value,
        UserState.BOT_OPENED.value,
    }:
        await ctx.users.set_state(user, UserState.WELCOME_SENT)
    await ctx.events.track(
        "welcome_sent",
        user_id=user.id,
        platform_user_id=platform_user_id,
        payload={"chat_id": chat_id, "message_id": message_id, "where": "channel"},
    )
    await ctx.session.flush()
    if message_id:
        await _notify_admins_about_welcome(ctx, nick, message_id, platform_user_id)
    return True


async def remove_channel_welcome_by_admin(ctx: ScenarioContext) -> bool:
    """Убирает приветствие из канала. Кнопка действует только для администратора и только пока подписчик не открыл материалы."""
    callback = ctx.update.get("callback") or {}
    raw_payload = str(callback.get("payload") or "")
    if raw_payload != REMOVE_PAYLOAD and not raw_payload.startswith(f"{REMOVE_PAYLOAD}:"):
        return False

    callback_id = callback.get("callback_id")

    async def _answer(text: str) -> None:
        if not callback_id:
            return
        try:
            await ctx.api.answer_callback(str(callback_id), notification=text)
        except Exception:
            logger.warning("Не удалось ответить на кнопку удаления приветствия")

    message_id = (
        raw_payload.split(":", 1)[1]
        if raw_payload.startswith(f"{REMOVE_PAYLOAD}:")
        else extract_message_id(ctx.update)
    )
    row = None
    if message_id:
        row = (
            await ctx.session.execute(
                select(ChannelWelcome).where(
                    ChannelWelcome.message_id == message_id,
                    ChannelWelcome.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
    if row is None or row.materials_opened_at is not None:
        await _answer("Сообщение уже нельзя убрать: подписчик открыл материалы или его уже удалили.")
        return True

    clicker = extract_user(ctx.update) or {}
    try:
        clicker_id = int(clicker.get("user_id"))
    except (TypeError, ValueError):
        await _answer("Не удалось определить, кто нажал кнопку.")
        return True

    if not await _may_remove_welcome(ctx, clicker_id, int(row.platform_chat_id)):
        await _answer("Убрать сообщение из канала может только администратор.")
        return True

    method = getattr(ctx.api, "delete_message", None)
    if method is None:
        await _answer("Не удалось удалить сообщение.")
        return True
    try:
        await method(row.message_id)
    except MaxApiError as exc:
        logger.warning(
            "Admin welcome delete failed message_id=%s status=%s",
            row.message_id,
            exc.status_code,
        )
        await _answer("Не удалось удалить сообщение из канала.")
        return True
    except Exception:
        logger.exception("Admin welcome delete failed message_id=%s", row.message_id)
        await _answer("Не удалось удалить сообщение из канала.")
        return True

    row.deleted_at = datetime.now(timezone.utc)
    await ctx.session.flush()
    await _answer("Сообщение убрано из канала.")
    return True


async def _notify_admins_about_welcome(
    ctx: ScenarioContext,
    nick: str,
    message_id: str,
    subscriber_id: int,
) -> None:
    """Кнопка удаления уходит в личку администраторам: на посте канала её видели бы все."""
    api = ctx.api
    if api is None:
        return
    text = (
        f"В канале опубликовано приветствие для {nick}. "
        "Если подписчик не нажмёт «Получить полезные материалы», "
        "это сообщение можно убрать из канала."
    )
    buttons = inline_keyboard(
        [[callback_button(REMOVE_BUTTON_TEXT, f"{REMOVE_PAYLOAD}:{message_id}")]]
    )
    for admin_id in await _bot_admin_ids(ctx):
        if admin_id == subscriber_id:
            continue
        admin = await ctx.users.get_by_platform_id(admin_id)
        try:
            if admin is not None and admin.dialog_chat_id:
                await api.send_message_to_chat(
                    int(admin.dialog_chat_id),
                    text,
                    attachments=[buttons],
                    format=None,
                )
            else:
                await api.send_message_to_user(
                    admin_id,
                    text,
                    attachments=[buttons],
                    format=None,
                )
        except Exception:
            logger.exception("Не удалось отправить кнопку удаления администратору %s", admin_id)


async def _bot_admin_ids(ctx: ScenarioContext) -> set[int]:
    from app.admin_access import parse_admin_ids
    from app.config import get_settings
    from app.db.models import User

    ids = set(parse_admin_ids(get_settings().admin_platform_user_ids))
    rows = (
        await ctx.session.execute(
            select(User.platform_user_id).where(User.is_admin.is_(True))
        )
    ).scalars()
    ids.update(int(item) for item in rows)
    return ids


async def _may_remove_welcome(ctx: ScenarioContext, platform_user_id: int, chat_id: int) -> bool:
    user = await ctx.users.get_by_platform_id(platform_user_id)
    if is_bot_admin(platform_user_id, user=user):
        return True
    method = getattr(ctx.api, "get_chat_admins", None)
    if method is None:
        return False
    try:
        payload = await method(int(chat_id))
    except Exception:
        logger.exception("Не удалось прочитать администраторов канала %s", chat_id)
        return False
    from app.services.bot_groups import _admin_user_ids

    admin_ids = _admin_user_ids(payload) or []
    return platform_user_id in admin_ids


async def delete_channel_welcomes(
    ctx: ScenarioContext,
    platform_user_id: int,
    *,
    opened_materials: bool = False,
) -> None:
    """Удаляет приветствия канала после того, как подписчик открыл бота."""
    rows = list(
        (
            await ctx.session.execute(
                select(ChannelWelcome).where(
                    ChannelWelcome.platform_user_id == platform_user_id,
                    ChannelWelcome.deleted_at.is_(None),
                )
            )
        ).scalars()
    )
    if not rows:
        return
    method = getattr(ctx.api, "delete_message", None)
    if method is None:
        logger.warning("Cannot delete channel welcome: API has no delete_message")
        return
    now = datetime.now(timezone.utc)
    for row in rows:
        if opened_materials:
            row.materials_opened_at = now
        try:
            await method(row.message_id)
        except MaxApiError as exc:
            logger.warning(
                "Channel welcome delete failed message_id=%s status=%s",
                row.message_id,
                exc.status_code,
            )
            continue
        except Exception:
            logger.exception("Channel welcome delete failed message_id=%s", row.message_id)
            continue
        row.deleted_at = now
    await ctx.session.flush()


def _welcome_is_fresh(row: ChannelWelcome) -> bool:
    created = row.created_at
    if created is None:
        return False
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - created < _REPEAT_GUARD


async def _open_channel_welcome(
    ctx: ScenarioContext, platform_user_id: int, chat_id: int
) -> ChannelWelcome | None:
    return (
        await ctx.session.execute(
            select(ChannelWelcome).where(
                ChannelWelcome.platform_user_id == platform_user_id,
                ChannelWelcome.platform_chat_id == chat_id,
                ChannelWelcome.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()


async def deliver_materials_offer(
    ctx: ScenarioContext,
    user,
    platform_user_id: int,
    *,
    nick: str | None = None,
) -> bool:
    """Личное предложение перейти в бота и получить материалы. False, если MAX не принял сообщение."""
    if user.welcome_sent:
        return False

    name = nick or user.name or "друг"
    result = await ctx.messaging.safe_send_templated(
        platform_user_id,
        "new_subscriber_welcome",
        variables={"name": name, "first_name": name},
        button_codes=["useful_materials"],
    )
    if not result:
        logger.error("Welcome not sent for user %s — state unchanged", platform_user_id)
        return False

    message_id = None
    if isinstance(result, dict):
        message = result.get("message") or result
        body = message.get("body") if isinstance(message, dict) else None
        if isinstance(body, dict):
            message_id = body.get("mid")
        elif isinstance(message, dict):
            message_id = message.get("id") or message.get("mid")

    user.welcome_sent = True
    user.welcome_sent_at = datetime.now(timezone.utc)
    user.welcome_message_id = str(message_id) if message_id else None
    if user.state in {
        UserState.NEW_SUBSCRIBER.value,
        UserState.BOT_OPENED.value,
    }:
        await ctx.users.set_state(user, UserState.WELCOME_SENT)
    await ctx.events.track(
        "welcome_sent",
        user_id=user.id,
        platform_user_id=platform_user_id,
        payload={"message_id": user.welcome_message_id},
    )
    return True


async def _is_tracked_membership(ctx: ScenarioContext, chat_id) -> bool:
    return await _membership_kind(ctx, chat_id) is not None


async def _membership_kind(ctx: ScenarioContext, chat_id) -> str | None:
    """channel или chat, если бот там администратор."""
    from app.config import get_settings
    from app.services.bot_groups import get_by_chat_id

    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return None

    settings = get_settings()
    if settings.channel_chat_id and cid == int(settings.channel_chat_id):
        return "channel"

    row = await get_by_chat_id(ctx.session, cid)
    if row is None or row.status != "active":
        return None
    if row.chat_type == "channel":
        return "channel"
    if row.chat_type == "chat":
        return "chat"
    return None
