"""Incident threads in the operator's direct messages (feature 148). Bot token only.

The key of each message travels in its metadata, which readers do not see and Slack returns, so a
message whose delivery is uncertain can be found again.
"""

from __future__ import annotations

from typing import Any

from obi.core.config import Config
from obi.core.incidents.sender import Refused, Unknown

EVENT = "obi_incident"
#: Slack's words for "that message, or its conversation, is not there any more".
GONE = {"message_not_found", "thread_not_found", "cant_update_message"}
#: Slack answered, but may already have acted.
UNCERTAIN = {"internal_error", "fatal_error", "request_timeout", "service_unavailable"}


class SlackIncidents:
    def __init__(self, web: Any, recipient: str) -> None:
        self._web, self._recipient = web, recipient
        self._channel: str | None = None

    @classmethod
    def from_config(cls, config: Config) -> SlackIncidents:
        assert config.slack is not None and config.incidents is not None
        from slack_sdk.web import WebClient

        web = WebClient(token=config.slack.bot_token.reveal(), timeout=10)
        chosen = config.incidents.slack_user or config.watch.slack_user
        return cls(web, chosen or config.slack.allowlist[0])

    def post(self, text: str, key: str, thread: str | None = None) -> str:
        channel = self._dm()
        answer = self._ask(
            self._web.chat_postMessage,
            channel=channel, text=text, thread_ts=thread, unfurl_links=False, unfurl_media=False,
            metadata={"event_type": EVENT, "event_payload": {"key": key}},
        )  # fmt: skip
        return str(answer["ts"])

    def edit(self, ts: str, text: str) -> None:
        self._ask(self._web.chat_update, channel=self._dm(), ts=ts, text=text)

    def find(self, key: str, thread: str | None = None) -> str | None:
        kwargs: dict[str, Any] = {
            "channel": self._dm(), "limit": 200, "include_all_metadata": True,
        }  # fmt: skip
        read = self._web.conversations_history
        if thread is not None:
            read, kwargs["ts"] = self._web.conversations_replies, thread
        try:
            for _ in range(5):
                answer = self._ask(read, **kwargs)
                for message in answer.get("messages") or []:
                    meta = message.get("metadata") or {}
                    if (meta.get("event_payload") or {}).get("key") == key:
                        return str(message["ts"])
                cursor = (answer.get("response_metadata") or {}).get("next_cursor")
                if not cursor:
                    return None
                kwargs["cursor"] = cursor
        except Refused as exc:
            if exc.gone:
                return None
            # Not being able to look is not the same as not being there.
            raise Unknown(str(exc)) from exc
        return None

    def _dm(self) -> str:
        if self._channel is None:
            answer = self._ask(self._web.conversations_open, users=[self._recipient])
            self._channel = str(answer["channel"]["id"])
        return self._channel

    @staticmethod
    def _ask(method: Any, **kwargs: Any) -> Any:
        try:
            return method(**kwargs)
        except Exception as exc:
            response = getattr(exc, "response", None)
            code = ""
            if response is not None:
                try:
                    code = str(response.get("error") or "")
                except Exception:  # noqa: BLE001 — an answer that cannot be read is no answer
                    code = ""
            if code and code not in UNCERTAIN:
                raise Refused(code, gone=code in GONE) from exc
            raise Unknown(code or type(exc).__name__) from exc
