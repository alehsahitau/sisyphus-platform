"""Approvals capability: DTO, порты и сценарии durable HITL.

Модули импортируются напрямую (`src.application.approvals.proposal_service`
и т.п.); пакет не реэкспортирует их, чтобы не создавать циклы между
`proposal_service`, `resolve_approval` и `resume_run`.
"""

__all__: list[str] = []
