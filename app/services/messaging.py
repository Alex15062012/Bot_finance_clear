from __future__ import annotations

import asyncio
import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Material, MaterialType
from app.db.models.material_file import MaterialFile
from app.services.material_files import file_path, list_files
from app.config import link_opens_bot
from app.max_api.client import (
    MaxApiClient,
    MaxApiError,
    callback_button,
    inline_keyboard,
    is_attachment_not_ready,
    link_button,
    message_button,
)

_FILE_READY_DELAYS = (0.8, 1.6, 3.2, 5.0, 8.0)
from app.services.content import ContentService
from app.services.templates import render_template
from app.services.users import UserService

logger = logging.getLogger(__name__)


class MessagingService:
    def __init__(
        self,
        session: AsyncSession,
        api: MaxApiClient,
        content: ContentService,
    ):
        self.session = session
        self.api = api
        self.content = content
        self.users = UserService(session)

    async def _send(
        self,
        platform_user_id: int,
        text: str,
        *,
        attachments: list[dict[str, Any]] | None = None,
        format: str | None = "markdown",
        chat_id: int | None = None,
        link: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        В личку MAX надёжнее слать по dialog chat_id.
        user_id часто даёт 403 chat.denied / Invalid chatId: 0.
        """
        resolved_chat_id = chat_id
        if resolved_chat_id is None:
            user = await self.users.get_by_platform_id(platform_user_id)
            if user and user.dialog_chat_id:
                resolved_chat_id = int(user.dialog_chat_id)

        if resolved_chat_id:
            try:
                chat_kwargs: dict[str, Any] = {
                    "attachments": attachments,
                    "format": format,
                }
                if link:
                    chat_kwargs["link"] = link
                return await self.api.send_message_to_chat(
                    resolved_chat_id,
                    text,
                    **chat_kwargs,
                )
            except MaxApiError as exc:
                if is_attachment_not_ready(exc):
                    raise
                logger.warning(
                    "send by chat_id=%s failed (%s), fallback to user_id=%s: %s",
                    resolved_chat_id,
                    exc.status_code,
                    platform_user_id,
                    exc.body,
                )

        user_kwargs: dict[str, Any] = {
            "attachments": attachments,
            "format": format,
        }
        if link:
            user_kwargs["link"] = link
        return await self.api.send_message_to_user(
            platform_user_id,
            text,
            **user_kwargs,
        )

    async def send_templated(
        self,
        user_id: int,
        message_code: str,
        *,
        variables: dict[str, Any] | None = None,
        button_codes: list[str] | None = None,
        extra_rows: list[list[dict[str, Any]]] | None = None,
        chat_id: int | None = None,
    ) -> dict[str, Any]:
        template = await self.content.get_message(message_code)
        if not template:
            raise ValueError(f"Message template not found: {message_code}")

        text = render_template(template.text, variables)
        attachments: list[dict[str, Any]] = []

        if button_codes:
            rows: list[list[dict[str, Any]]] = []
            for code in button_codes:
                button = await self.content.get_button(code)
                if not button:
                    logger.warning("Button not found: %s", code)
                    continue
                built = await self._build_button(button)
                if built:
                    rows.append([built])
            if extra_rows:
                rows.extend(extra_rows)
            if rows:
                attachments.append(inline_keyboard(rows))

        return await self._send(
            user_id,
            text,
            attachments=attachments or None,
            chat_id=chat_id,
        )

    async def _build_button(self, button) -> dict[str, Any] | None:
        action = button.action_type
        if action in {"open_bot", "link"}:
            url = button.url
            if action == "open_bot" and not link_opens_bot(url):
                from app.config import get_settings

                live = get_settings().materials_deeplink
                url = live if link_opens_bot(live) else url
            if not url and action == "open_bot":
                url = await self.content.get_setting("useful_materials_deeplink")
            if url and (action != "open_bot" or link_opens_bot(url)):
                return link_button(button.title, url)
            return None
        if action == "callback":
            payload = button.payload or button.code
            return callback_button(button.title, payload)
        if action == "message":
            return message_button(button.title, button.payload or button.title)
        logger.warning("Unsupported button action_type=%s code=%s", action, button.code)
        return None

    async def send_material(
        self,
        user_id: int,
        material: Material,
        *,
        chat_id: int | None = None,
    ) -> dict[str, Any]:
        content_type = material.content_type
        text_parts: list[str] = []
        if material.title:
            text_parts.append(f"**{material.title}**")
        if material.description:
            text_parts.append(material.description)
        if content_type == MaterialType.TEXT.value and material.content:
            text_parts.append(material.content)
        if content_type == MaterialType.LINK.value and material.url:
            text_parts.append(material.url)
        if material.content and content_type not in {
            MaterialType.TEXT.value,
            MaterialType.LINK.value,
        }:
            text_parts.append(material.content)
        if material.url and content_type not in {MaterialType.LINK.value}:
            text_parts.append(material.url)

        text = "\n\n".join(part for part in text_parts if part) or material.title
        attachments: list[dict[str, Any]] | None = None

        if material.file_token:
            attachment_type = {
                MaterialType.IMAGE.value: "image",
                MaterialType.VIDEO.value: "video",
                MaterialType.DOCUMENT.value: "file",
            }.get(content_type, "file")
            attachments = [
                {"type": attachment_type, "payload": {"token": material.file_token}}
            ]
        elif content_type == MaterialType.IMAGE.value and material.url:
            attachments = [{"type": "image", "payload": {"url": material.url}}]

        pdfs = await list_files(self.session, material.id)
        uploaded = await self._pdf_attachments(pdfs)
        file_attachments = [item for _, item in uploaded]
        if file_attachments:
            attachments = (attachments or []) + file_attachments

        plain = text.replace("**", "")
        if file_attachments:
            try:
                return await self._send_when_files_ready(
                    user_id,
                    text,
                    attachments=attachments,
                    chat_id=chat_id,
                    format="markdown",
                )
            except MaxApiError as exc:
                if is_attachment_not_ready(exc):
                    raise
                logger.warning("Material send with markdown failed, retry plain text")
                try:
                    return await self._send_when_files_ready(
                        user_id,
                        plain,
                        attachments=attachments,
                        chat_id=chat_id,
                        format=None,
                    )
                except MaxApiError as exc2:
                    if is_attachment_not_ready(exc2):
                        raise
                    logger.warning(
                        "Material with files failed, sending text then files separately"
                    )
                    result = await self._send(
                        user_id,
                        plain,
                        format=None,
                        chat_id=chat_id,
                    )
                    for pdf, item in uploaded:
                        await self._send_when_files_ready(
                            user_id,
                            pdf.original_name,
                            attachments=[item],
                            chat_id=chat_id,
                            format=None,
                        )
                    return result

        try:
            return await self._send(
                user_id,
                text,
                attachments=attachments,
                chat_id=chat_id,
            )
        except MaxApiError:
            logger.warning("Material send with markdown failed, retry plain text")
            return await self._send(
                user_id,
                plain,
                attachments=attachments,
                format=None,
                chat_id=chat_id,
            )

    async def _send_when_files_ready(
        self,
        user_id: int,
        text: str,
        *,
        attachments: list[dict[str, Any]],
        chat_id: int | None,
        format: str | None,
    ) -> dict[str, Any]:
        """Повторяет отправку, пока MAX не закончит обработку PDF."""
        for attempt, delay in enumerate((*_FILE_READY_DELAYS, None)):
            try:
                return await self._send(
                    user_id,
                    text,
                    attachments=attachments,
                    format=format,
                    chat_id=chat_id,
                )
            except MaxApiError as exc:
                if delay is None or not is_attachment_not_ready(exc):
                    raise
                logger.warning(
                    "PDF ещё обрабатывается в MAX, повтор %s через %.1f с",
                    attempt + 1,
                    delay,
                )
                await asyncio.sleep(delay)
        raise RuntimeError("file send retry loop exited without a result")

    async def _pdf_attachments(
        self, pdfs: list[MaterialFile]
    ) -> list[tuple[MaterialFile, dict[str, Any]]]:
        attachments: list[tuple[MaterialFile, dict[str, Any]]] = []
        for pdf in pdfs:
            path = file_path(pdf)
            if not path.is_file():
                logger.warning("PDF missing on disk: %s", path)
                continue
            token = pdf.max_token
            if not token:
                try:
                    token = await self.api.upload_file(
                        pdf.original_name,
                        path.read_bytes(),
                    )
                except Exception:
                    logger.exception("Failed to upload PDF %s", pdf.original_name)
                    continue
                pdf.max_token = token
                await self.session.flush()
            attachments.append((pdf, {"type": "file", "payload": {"token": token}}))
        return attachments

    async def safe_send_templated(self, *args: Any, **kwargs: Any) -> dict[str, Any] | None:
        try:
            return await self.send_templated(*args, **kwargs)
        except MaxApiError:
            logger.exception("Failed to send templated message")
            return None
        except Exception:
            logger.exception("Unexpected error while sending message")
            return None
