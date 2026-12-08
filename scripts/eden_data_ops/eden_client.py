"""Eden MCP JSON-RPC client for report querying and DingTalk integration."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import requests

logger = logging.getLogger(__name__)

EDEN_MCP_URL = "http://eden-mcp-v2.mcp-infai.momo.com/"
ACCEPT_HEADER = "application/json, text/event-stream"


@dataclass
class EdenClient:
    api_key: str
    base_url: str = EDEN_MCP_URL
    timeout: int = 120
    max_retries: int = 2
    _call_id: int = field(default=0, init=False, repr=False)

    def _next_id(self) -> int:
        self._call_id += 1
        return self._call_id

    def _call(self, tool_name: str, arguments: dict[str, Any]) -> dict:
        """Low-level JSON-RPC tools/call invocation with retry."""
        payload = {
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
            "id": self._next_id(),
        }
        headers = {
            "x-hg-ai-agent-key": self.api_key,
            "Content-Type": "application/json",
            "Accept": ACCEPT_HEADER,
        }

        last_err: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                resp = requests.post(
                    self.base_url,
                    json=payload,
                    headers=headers,
                    timeout=self.timeout,
                )
                resp.raise_for_status()
                body = resp.json()

                if "error" in body:
                    raise RuntimeError(f"Eden RPC error: {body['error']}")

                result = body.get("result", {})
                if result.get("isError"):
                    text = self._extract_text(result)
                    raise RuntimeError(f"Eden tool error: {text}")

                return result

            except Exception as e:
                last_err = e
                if attempt < self.max_retries:
                    wait = 2 ** attempt
                    logger.warning("Eden call %s failed (attempt %d), retrying in %ds: %s",
                                   tool_name, attempt, wait, e)
                    time.sleep(wait)

        raise RuntimeError(f"Eden call {tool_name} failed after {self.max_retries} attempts") from last_err

    @staticmethod
    def _extract_text(result: dict) -> str:
        """Pull the text content from an Eden tools/call result."""
        for item in result.get("content", []):
            if item.get("type") == "text":
                return item["text"]
        return ""

    @staticmethod
    def _extract_json_data(text: str) -> list[dict] | None:
        """Extract the <json_data>...</json_data> block from Eden response text."""
        start = text.find("<json_data>")
        end = text.find("</json_data>")
        if start == -1 or end == -1:
            return None
        raw = text[start + len("<json_data>"):end].strip()
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("Failed to parse json_data block")
            return None

    # ── public API ─────────────────────────────────────────────

    def query_report(
        self,
        report_name: str,
        *,
        days: int | None = None,
        conditions: dict | None = None,
        fields: list[str] | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[dict]:
        """Query report data and return parsed rows.

        Args:
            start_date: Optional start date in YYYYMMDD format (for YoY queries).
            end_date: Optional end date in YYYYMMDD format.
        """
        args: dict[str, Any] = {"report_name": report_name}
        if days is not None:
            args["days"] = days
        if conditions:
            args["conditions"] = conditions
        if fields:
            args["fields"] = fields
        if start_date:
            args["start_date"] = start_date
        if end_date:
            args["end_date"] = end_date

        result = self._call("eden_report_query", args)
        text = self._extract_text(result)
        rows = self._extract_json_data(text)
        if rows is None:
            logger.warning("No json_data in response for %s", report_name)
            return []
        return rows

    def query_report_image(
        self,
        report_name: str,
        *,
        days: int | None = None,
        conditions: dict | None = None,
        send_dingtalk: bool = False,
        dingtalk: dict | None = None,
    ) -> dict:
        """Query report and optionally send as image to DingTalk.

        Returns the full result dict (contains image_base64, image_ref, etc.).
        """
        args: dict[str, Any] = {
            "report_name": report_name,
            "return_image": True,
        }
        if days is not None:
            args["days"] = days
        if conditions:
            args["conditions"] = conditions
        if send_dingtalk and dingtalk:
            args["send_dingtalk"] = True
            args["dingtalk"] = dingtalk

        result = self._call("eden_report_query", args)
        text = self._extract_text(result)
        return {"text": text, "content": result.get("content", [])}

    def report_info(self, report_name: str) -> str:
        """Get report configuration info as raw text."""
        result = self._call("eden_report_info", {"report_name": report_name})
        return self._extract_text(result)

    def get_holidays(self, start_date: str, end_date: str, countries: list[str] | None = None) -> str:
        """Query holiday calendar. Dates in YYYY-MM-DD format."""
        args: dict[str, Any] = {"start_date": start_date, "end_date": end_date}
        if countries:
            args["countries"] = countries
        result = self._call("eden_holiday_calendar", args)
        return self._extract_text(result)

    def calc(self, data: list[dict], calcs: list[dict]) -> str:
        """Invoke eden_calc for structured calculations."""
        result = self._call("eden_calc", {"data": data, "calcs": calcs})
        return self._extract_text(result)

    def send_dingtalk(
        self,
        *,
        dingtalk: dict,
        image_base64: str | None = None,
        image_url: str | None = None,
        title: str | None = None,
        text: str | None = None,
        text_only: bool = False,
    ) -> str:
        """Send a message to DingTalk group."""
        args: dict[str, Any] = {"dingtalk": dingtalk}
        if image_base64:
            args["image_base64"] = image_base64
        if image_url:
            args["image_url"] = image_url
        if title:
            args["title"] = title
        if text:
            args["text"] = text
        if text_only:
            args["text_only"] = True

        result = self._call("eden_dingtalk_send", args)
        return self._extract_text(result)
