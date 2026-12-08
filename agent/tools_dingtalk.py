"""钉钉群机器人通知工具。"""

import os

import httpx
from langchain_core.tools import tool

DINGTALK_WEBHOOK = os.getenv("DINGTALK_WEBHOOK", "")


@tool
def dingtalk_notify(title: str, content: str, at_mobiles: str = "") -> str:
    """发送分析结果到钉钉群（Markdown 格式）。使用项目配置的默认钉钉群。

    Args:
        title: 消息标题（如 'Bug #123 分析报告'）
        content: Markdown 格式的消息正文
        at_mobiles: 需要 @ 的手机号，多个用逗号分隔（可选）
    """
    webhook = DINGTALK_WEBHOOK
    if not webhook:
        return "错误：未配置 DINGTALK_WEBHOOK 环境变量"

    mobiles = [m.strip() for m in at_mobiles.split(",") if m.strip()] if at_mobiles else []

    payload = {
        "msgtype": "markdown",
        "markdown": {
            "title": title,
            "text": content,
        },
    }
    if mobiles:
        payload["at"] = {"atMobiles": mobiles, "isAtAll": False}

    try:
        resp = httpx.post(webhook, json=payload, timeout=10)
        data = resp.json()
        if data.get("errcode") == 0:
            return f"已发送钉钉通知: {title}"
        return f"钉钉发送失败: {data.get('errmsg', resp.text)}"
    except Exception as e:
        return f"钉钉通知异常: {e}"


DINGTALK_TOOLS = [dingtalk_notify]
