"""Member capability filtering and original-tool provenance within a root run."""
from __future__ import annotations

from copy import deepcopy

from app.harness.memory.tool_context import SessionToolContext


class MemberToolExecutor:
    def __init__(self, executor, role):
        self.executor = executor
        self.allowed = {'rag'}
        if role in {'finance', 'risk'}:
            self.allowed |= {'get_financials', 'calculate_metrics', 'analyze_financials'}

    def schemas(self):
        return [item for item in self.executor.schemas() if item['function']['name'] in self.allowed]

    def execute_controlled(self, name, arguments, *, check):
        if name not in self.allowed:
            return {'error': 'This tool is not available to this team member'}
        controlled = getattr(self.executor, 'execute_controlled', None)
        return controlled(name, arguments, check=check) if controlled else self.executor.execute(name, arguments)

    def execute(self, name, arguments):
        return self.execute_controlled(name, arguments, check=lambda: None)

    def restore_receipt(self, name, arguments, result):
        if name not in self.allowed:
            raise PermissionError('Receipt capability is not available to this member')
        restore = getattr(self.executor, 'restore_receipt', None)
        if restore is not None:
            restore(name, arguments, result)


class MemberToolContext(SessionToolContext):
    """Originals stay under root for archive compatibility; provenance is explicit."""
    def __init__(self, *args, agent_id, team_store, **kwargs):
        super().__init__(*args, **kwargs)
        self.agent_id, self.team_store = agent_id, team_store
        self.original_ids = []
        self.records = []

    def record(self, name, arguments, result):
        result_id = super().record(name, arguments, result)
        self.original_ids.append(result_id)
        self.records.append({'id': result_id, 'name': name, 'arguments': deepcopy(arguments), 'result': result})
        # A compact reference records which member actually executed the tool.
        # It is not exposed as source evidence or fed into model synthesis.
        self.team_store.add_task('tool-' + result_id, self.agent_id, name, kind='tool')
        task = self.team_store.update_task('tool-' + result_id, actor=self.agent_id,
                                          expected_revision=0, status='running')
        self.team_store.update_task(task['id'], actor=self.agent_id, expected_revision=task['revision'],
                                   status='completed', result={'tool_result_id': result_id, 'tool': name})
        return result_id
