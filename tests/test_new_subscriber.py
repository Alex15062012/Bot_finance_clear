from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings
from app.db.base import Base
from app.db.models import UserState
from app.db.models.bot_group import BotGroup
from app.db.models.channel_welcome import ChannelWelcome
from app.db.models.channel_schedule import ChannelSchedule
from app.db.models.message import MessageTemplate
from app.max_api.client import MaxApiError
from app.scenarios.base import ScenarioContext
from app.scenarios.bot_lifecycle import BotLifecycleScenario
from app.scenarios.menu import MenuScenario
from app.scenarios.new_subscriber import NewSubscriberScenario
from app.scenarios.registry import build_scenarios
from app.seed.content_seed import WELCOME_TEXT, _LEGACY_WELCOME_TEXT, seed_content
from app.services.channel_broadcast import due_slot_keys, send_due_broadcasts
from app.services.content import ContentService
from app.services.events import EventService
from app.services.leads import LeadService
from app.services.users import UserService

MOSCOW = timezone(timedelta(hours=3))


class _Api:
    def __init__(self):
        self.chats: list[int] = []

    async def send_message_to_chat(self, chat_id, text, **kwargs):
        self.chats.append(chat_id)
        self.last_text = text
        self.last_attachments = kwargs.get("attachments")
        return {"ok": True}


class _Messaging:
    def __init__(self):
        self.codes: list[str] = []
        self.chat_ids: list[int | None] = []
        self.names: list[str] = []
        self.buttons: list[list[str] | None] = []
        self.extra_rows: list = []

    async def safe_send_templated(self, user_id, code, **kwargs):
        self.codes.append(code)
        self.chat_ids.append(kwargs.get("chat_id"))
        variables = kwargs.get("variables") or {}
        self.names.append(variables.get("name"))
        self.buttons.append(kwargs.get("button_codes"))
        self.extra_rows.append(kwargs.get("extra_rows"))
        return {"message": {"body": {"mid": "m1"}}}


class _DeleteApi:
    def __init__(self):
        self.deleted: list[str] = []
        self.notifications: list[str] = []

    async def delete_message(self, message_id: str):
        self.deleted.append(message_id)
        return {"success": True}

    async def answer_callback(self, callback_id: str, notification: str | None = None):
        if notification:
            self.notifications.append(notification)


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with factory() as s:
        yield s
    await engine.dispose()


def _ctx(session, messaging, update) -> ScenarioContext:
    return ScenarioContext(
        session=session,
        api=None,  # type: ignore[arg-type]
        update=update,
        users=UserService(session),
        content=ContentService(session),
        events=EventService(session),
        leads=LeadService(session),
        messaging=messaging,  # type: ignore[arg-type]
    )


def _added(chat_id: int) -> dict:
    return {
        "update_type": "user_added",
        "chat_id": chat_id,
        "user": {"user_id": 42, "name": "Анна", "is_bot": False},
    }


@pytest.mark.asyncio
async def test_new_subscriber_in_tracked_channel_gets_materials_offer(session):
    session.add(
        BotGroup(platform_chat_id=-100, chat_type="channel", status="active", title="Канал")
    )
    await session.flush()
    messaging = _Messaging()
    assert await NewSubscriberScenario().handle(_ctx(session, messaging, _added(-100))) is True
    assert messaging.codes == ["new_subscriber_welcome"]
    assert messaging.chat_ids == [-100]
    assert messaging.names == ["Анна"]
    assert messaging.buttons == [["useful_materials"]]
    assert messaging.extra_rows == [None]


@pytest.mark.asyncio
async def test_new_subscriber_outside_tracked_chats_is_skipped(session):
    messaging = _Messaging()
    assert await NewSubscriberScenario().handle(_ctx(session, messaging, _added(-5))) is True
    assert messaging.codes == []


def test_default_slots_are_ten_and_sixteen_moscow():
    from app.services.channel_broadcast import default_rules

    rules = default_rules()
    assert due_slot_keys(datetime(2026, 9, 30, 10, 5, tzinfo=MOSCOW), rules)
    assert due_slot_keys(datetime(2026, 9, 30, 16, 0, tzinfo=MOSCOW), rules)
    assert due_slot_keys(datetime(2026, 9, 30, 11, 0, tzinfo=MOSCOW), rules) == []


@pytest.mark.asyncio
async def test_channel_invite_is_sent_once_per_slot(session):
    session.add(
        BotGroup(platform_chat_id=-100, chat_type="channel", status="active", title="Канал")
    )
    session.add(
        BotGroup(platform_chat_id=-200, chat_type="chat", status="active", title="Группа")
    )
    await session.flush()
    api = _Api()
    now = datetime(2026, 9, 30, 10, 1, tzinfo=MOSCOW)
    assert await send_due_broadcasts(session, api, now=now) == 1
    assert api.chats == [-100]
    assert api.last_attachments
    assert await send_due_broadcasts(session, api, now=now) == 0
    assert api.chats == [-100]

    later = datetime(2026, 9, 30, 16, 0, tzinfo=MOSCOW)
    assert await send_due_broadcasts(session, api, now=later) == 1
    assert api.chats == [-100, -100]
    assert "start=question" in str(api.last_attachments)
    assert get_settings().question_deeplink in str(api.last_attachments)


def test_utc_morning_is_moscow_ten():
    from app.services.channel_broadcast import default_rules

    utc = datetime(2026, 9, 30, 7, 0, tzinfo=timezone.utc)
    assert due_slot_keys(utc, default_rules())


@pytest.mark.asyncio
async def test_weekday_and_date_rules_replace_daily_defaults(session):
    session.add(
        BotGroup(platform_chat_id=-100, chat_type="channel", status="active", title="Канал")
    )
    session.add(
        ChannelSchedule(mode="weekday", weekday=0, send_time="10:00", is_active=True)
    )
    session.add(
        ChannelSchedule(mode="date", on_date="2026-10-05", send_time="12:00", is_active=True)
    )
    await session.flush()
    api = _Api()
    wednesday = datetime(2026, 9, 30, 10, 5, tzinfo=MOSCOW)
    assert wednesday.weekday() == 2
    assert await send_due_broadcasts(session, api, now=wednesday) == 0

    monday = datetime(2026, 9, 28, 10, 5, tzinfo=MOSCOW)
    assert monday.weekday() == 0
    assert await send_due_broadcasts(session, api, now=monday) == 1

    once = datetime(2026, 10, 5, 12, 10, tzinfo=MOSCOW)
    assert await send_due_broadcasts(session, api, now=once) == 1
    assert api.chats == [-100, -100]


@pytest.mark.asyncio
async def test_channel_welcome_is_deleted_when_subscriber_opens_bot(session):
    session.add(
        BotGroup(platform_chat_id=-100, chat_type="channel", status="active", title="Канал")
    )
    await session.flush()
    messaging = _Messaging()
    api = _DeleteApi()
    added = {
        "update_type": "user_added",
        "chat_id": -100,
        "user": {
            "user_id": 42,
            "name": "Анна",
            "username": "anna",
            "is_bot": False,
        },
    }
    ctx = _ctx(session, messaging, added)
    ctx.api = api
    assert await NewSubscriberScenario().handle(ctx) is True
    assert messaging.chat_ids == [-100]
    assert messaging.names == ["@anna"]

    started = {
        "update_type": "bot_started",
        "payload": "materials",
        "chat_id": 50,
        "user": {"user_id": 42, "name": "Анна", "username": "anna"},
    }
    opened = _ctx(session, messaging, started)
    opened.api = api
    messaging.codes.clear()
    assert await BotLifecycleScenario().handle(opened) is False
    assert api.deleted == ["m1"]
    assert messaging.codes == []
    row = (await session.execute(select(ChannelWelcome))).scalar_one()
    assert row.deleted_at is not None
    assert row.materials_opened_at is not None
    assert row.platform_chat_id == -100


@pytest.mark.asyncio
async def test_opening_bot_without_materials_keeps_channel_welcome(session):
    session.add(
        ChannelWelcome(
            platform_user_id=42,
            platform_chat_id=-100,
            message_id="m1",
        )
    )
    await session.flush()
    api = _DeleteApi()
    started = {
        "update_type": "bot_started",
        "chat_id": 50,
        "user": {"user_id": 42, "name": "Анна"},
    }
    ctx = _ctx(session, _Messaging(), started)
    ctx.api = api
    assert await BotLifecycleScenario().handle(ctx) is False
    assert api.deleted == []
    row = (await session.execute(select(ChannelWelcome))).scalar_one()
    assert row.deleted_at is None


def _remove_click(user_id: int, *, mid: str = "m1") -> dict:
    return {
        "update_type": "message_callback",
        "callback": {
            "callback_id": "cb",
            "payload": "welcome_remove:m1",
            "user": {"user_id": user_id, "name": "Кто-то"},
        },
        "message": {"body": {"mid": mid}},
    }


@pytest.mark.asyncio
async def test_remove_button_is_sent_only_to_admin(session):
    session.add(
        BotGroup(platform_chat_id=-100, chat_type="channel", status="active", title="Канал")
    )
    users = UserService(session)
    admin, _ = await users.get_or_create(7, name="Админ")
    admin.is_admin = True
    await session.flush()

    class _NotifyApi:
        def __init__(self):
            self.user_ids: list[int] = []
            self.payloads: list[str] = []

        async def send_message_to_user(self, user_id, text, **kwargs):
            self.user_ids.append(user_id)
            buttons = ((kwargs.get("attachments") or [{}])[0].get("payload") or {}).get("buttons") or []
            for row in buttons:
                for button in row:
                    self.payloads.append(str(button.get("payload")))
            return {"ok": True}

    api = _NotifyApi()
    ctx = _ctx(session, _Messaging(), _added(-100))
    ctx.api = api
    ctx.users = users
    assert await NewSubscriberScenario().handle(ctx) is True
    assert 7 in api.user_ids
    assert 42 not in api.user_ids
    assert api.payloads
    assert set(api.payloads) == {"welcome_remove:m1"}


@pytest.mark.asyncio
async def test_admin_removes_unopened_channel_welcome(session):
    session.add(
        ChannelWelcome(
            platform_user_id=42,
            platform_chat_id=-100,
            message_id="m1",
        )
    )
    users = UserService(session)
    admin, _ = await users.get_or_create(7, name="Админ")
    admin.is_admin = True
    await session.flush()
    api = _DeleteApi()
    ctx = _ctx(session, _Messaging(), _remove_click(7))
    ctx.api = api
    ctx.users = users
    assert await NewSubscriberScenario().handle(ctx) is True
    assert api.deleted == ["m1"]
    assert api.notifications == ["Сообщение убрано из канала."]
    row = (await session.execute(select(ChannelWelcome))).scalar_one()
    assert row.deleted_at is not None


@pytest.mark.asyncio
async def test_subscriber_cannot_remove_channel_welcome(session):
    session.add(
        ChannelWelcome(
            platform_user_id=42,
            platform_chat_id=-100,
            message_id="m1",
        )
    )
    await session.flush()
    api = _DeleteApi()
    ctx = _ctx(session, _Messaging(), _remove_click(42))
    ctx.api = api
    assert await NewSubscriberScenario().handle(ctx) is True
    assert api.deleted == []
    assert "только администратор" in api.notifications[0]


@pytest.mark.asyncio
async def test_admin_cannot_remove_welcome_after_materials_opened(session):
    session.add(
        ChannelWelcome(
            platform_user_id=42,
            platform_chat_id=-100,
            message_id="m1",
            materials_opened_at=datetime.now(timezone.utc),
        )
    )
    users = UserService(session)
    admin, _ = await users.get_or_create(7, name="Админ")
    admin.is_admin = True
    await session.flush()
    api = _DeleteApi()
    ctx = _ctx(session, _Messaging(), _remove_click(7))
    ctx.api = api
    ctx.users = users
    assert await NewSubscriberScenario().handle(ctx) is True
    assert api.deleted == []


@pytest.mark.asyncio
async def test_new_subscription_posts_welcome_again(session):
    session.add(
        BotGroup(platform_chat_id=-100, chat_type="channel", status="active", title="Канал")
    )
    session.add(
        ChannelWelcome(
            platform_user_id=42,
            platform_chat_id=-100,
            message_id="old",
            created_at=datetime.now(timezone.utc) - timedelta(minutes=10),
        )
    )
    await session.flush()
    messaging = _Messaging()
    assert await NewSubscriberScenario().handle(_ctx(session, messaging, _added(-100))) is True
    assert messaging.chat_ids == [-100]


@pytest.mark.asyncio
async def test_duplicate_subscription_does_not_post_twice(session):
    session.add(
        BotGroup(platform_chat_id=-100, chat_type="channel", status="active", title="Канал")
    )
    await session.flush()
    messaging = _Messaging()
    scenario = NewSubscriberScenario()
    assert await scenario.handle(_ctx(session, messaging, _added(-100))) is True
    assert await scenario.handle(_ctx(session, messaging, _added(-100))) is True
    assert messaging.chat_ids == [-100]


@pytest.mark.asyncio
async def test_welcome_is_sent_when_subscriber_opens_bot(session):
    users = UserService(session)
    user, _ = await users.get_or_create(42, name="Анна")
    user.subscribed_at = datetime.now(timezone.utc)
    await session.flush()
    messaging = _Messaging()
    update = {
        "update_type": "bot_started",
        "user": {"user_id": 42, "name": "Анна"},
        "chat_id": 50,
    }
    ctx = _ctx(session, messaging, update)
    ctx.users = users
    assert await BotLifecycleScenario().handle(ctx) is False
    assert messaging.codes == ["new_subscriber_welcome"]
    assert user.welcome_sent is True


@pytest.mark.asyncio
async def test_failed_channel_post_is_retried(session):
    session.add(
        BotGroup(platform_chat_id=-100, chat_type="channel", status="active", title="Канал")
    )
    session.add(
        BotGroup(platform_chat_id=-300, chat_type="channel", status="removed", title="Старый")
    )
    await session.flush()

    class _Flaky:
        def __init__(self):
            self.calls = 0

        async def send_message_to_chat(self, chat_id, text, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise MaxApiError("fail", status_code=400, body="no")
            return {"ok": True}

    api = _Flaky()
    now = datetime(2026, 9, 30, 10, 0, tzinfo=MOSCOW)
    assert await send_due_broadcasts(session, api, now=now) == 0
    assert await send_due_broadcasts(session, api, now=now) == 1
    assert api.calls == 2


@pytest.mark.asyncio
async def test_group_member_gets_offer_removed_group_does_not(session):
    session.add(BotGroup(platform_chat_id=-7, chat_type="chat", status="active", title="Группа"))
    session.add(BotGroup(platform_chat_id=-8, chat_type="channel", status="removed", title="Архив"))
    await session.flush()
    messaging = _Messaging()
    scenario = NewSubscriberScenario()
    assert await scenario.handle(_ctx(session, messaging, _added(-7))) is True
    assert messaging.codes == ["new_subscriber_welcome"]
    assert messaging.chat_ids == [None]
    messaging.codes.clear()
    assert await scenario.handle(_ctx(session, messaging, _added(-8))) is True
    assert messaging.codes == []


@pytest.mark.asyncio
async def test_welcome_does_not_reset_question_state(session):
    session.add(BotGroup(platform_chat_id=-100, chat_type="channel", status="active"))
    await session.flush()
    users = UserService(session)
    user, _ = await users.get_or_create(42, name="Анна")
    await users.set_state(user, UserState.AWAITING_QUESTION)
    messaging = _Messaging()
    ctx = _ctx(session, messaging, _added(-100))
    ctx.users = users
    assert await NewSubscriberScenario().handle(ctx) is True
    assert messaging.codes == ["new_subscriber_welcome"]
    assert user.state == UserState.AWAITING_QUESTION.value


@pytest.mark.asyncio
async def test_user_added_records_channel_and_sends_welcome(session):
    messaging = _Messaging()
    update = {
        "update_type": "user_added",
        "chat_id": -78476736273688,
        "is_channel": True,
        "user": {"user_id": 77, "name": "Олег", "is_bot": False},
    }
    ctx = _ctx(session, messaging, update)
    handled = False
    for scenario in build_scenarios():
        if await scenario.handle(ctx):
            handled = True
            break
    assert handled is True
    assert messaging.codes == ["new_subscriber_welcome"]
    row = (
        await session.execute(select(BotGroup).where(BotGroup.platform_chat_id == -78476736273688))
    ).scalar_one()
    assert row.chat_type == "channel"
    assert row.status == "active"

    api = _Api()
    now = datetime(2026, 9, 30, 16, 10, tzinfo=MOSCOW)
    assert await send_due_broadcasts(session, api, now=now) == 1
    assert api.chats == [-78476736273688]


@pytest.mark.asyncio
async def test_question_deeplink_opens_question_not_menu(session):
    messaging = _Messaging()
    users = UserService(session)
    update = {
        "update_type": "bot_started",
        "payload": "question",
        "chat_id": 50,
        "user": {"user_id": 15, "name": "Ира"},
    }
    ctx = _ctx(session, messaging, update)
    ctx.users = users
    assert await MenuScenario().handle(ctx) is True
    assert messaging.codes == ["question_request"]
    user = await users.get_by_platform_id(15)
    assert user is not None
    assert user.state == UserState.AWAITING_QUESTION.value


@pytest.mark.asyncio
async def test_seed_refreshes_only_untouched_welcome(session):
    session.add(
        MessageTemplate(
            code="new_subscriber_welcome",
            title="Старое",
            text=_LEGACY_WELCOME_TEXT,
            version=1,
        )
    )
    await session.commit()
    await seed_content(session)
    welcome = (
        await session.execute(
            select(MessageTemplate).where(MessageTemplate.code == "new_subscriber_welcome")
        )
    ).scalar_one()
    assert welcome.text == WELCOME_TEXT
    welcome.text = "Текст из админки"
    await session.commit()
    await seed_content(session)
    welcome = (
        await session.execute(
            select(MessageTemplate).where(MessageTemplate.code == "new_subscriber_welcome")
        )
    ).scalar_one()
    assert welcome.text == "Текст из админки"
    codes = (
        await session.execute(
            select(MessageTemplate.code).where(MessageTemplate.code.like("channel_question_%"))
        )
    ).scalars().all()
    assert set(codes) == {
        "channel_question_1",
        "channel_question_2",
        "channel_question_3",
        "channel_question_4",
    }
