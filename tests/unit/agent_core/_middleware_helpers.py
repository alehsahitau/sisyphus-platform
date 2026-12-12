"""Общие helpers для тестов middleware/composition root."""

from __future__ import annotations

from tests.unit.agent_core._fakes import StubToolRequest, ToolSupportingFakeModel

_FakeChatModel = ToolSupportingFakeModel
_StubToolRequest = StubToolRequest
