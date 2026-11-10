"""Persist reflection proposals supplied by an explicit analysis provider."""
import json
import inspect
import time
from core.critic import CriticModule
from core.database import DatabaseClient
from core.signals import SignalPulse
from core.vault import Vault
from core.strategy import StrategyProposal


class EvolutionEngine:
    def __init__(self, database_path, reflection_provider=None):
        self.database = DatabaseClient(database_path)
        self.db_path = self.database.config.database_path
        self.reflection_provider = reflection_provider

    async def run_reflection_cycle(self):
        """Pass each prioritized issue and its evidence to the provider.

        The caller owns issue scheduling and deduplication across cycles.
        A provider accepts (issue, traces) and returns logic_description and
        prompt_weights, or None when no update is appropriate.
        """
        if self.reflection_provider is None:
            raise RuntimeError("Configure a reflection provider before running a cycle")
        critic = CriticModule(self.db_path)
        versions = []
        for issue in await critic.fetch_high_priority_issues():
            try:
                content = json.loads(issue["content"] or "{}")
            except (TypeError, ValueError):
                content = {}
            context = content.get("context_blob", {}) if isinstance(content, dict) else {}
            session_id = context.get("session_id") if isinstance(context, dict) else None
            traces = critic.correlate_failures_to_signals(session_id) if session_id else []
            update = self.reflection_provider(issue, traces)
            if inspect.isawaitable(update):
                update = await update
            if update is not None:
                update = StrategyProposal.model_validate(update).model_dump()
                versions.append(self._commit_knowledge_update(
                    update["logic_description"], update["prompt_weights"]))
        return versions

    def reflect_session(self, issue, session_id):
        """Persist at most one provider update for a completed execution attempt."""
        if self.reflection_provider is None:
            raise RuntimeError("Configure a reflection provider before running a cycle")
        with self.database.connect() as connection:
            existing = connection.execute(
                "SELECT version_number FROM reflection_sources WHERE source_id = ?", (session_id,)).fetchone()
        if existing:
            return existing[0]
        traces = CriticModule(self.db_path).correlate_failures_to_signals(session_id)
        update = self.reflection_provider(issue, traces)
        if inspect.isawaitable(update):
            return self._await_reflection(update, session_id)
        return self._persist_reflection(update, session_id)

    def _persist_reflection(self, update, session_id):
        if update is None:
            return None
        update = StrategyProposal.model_validate(update).model_dump()
        return self._commit_knowledge_update(
            update["logic_description"], update["prompt_weights"], source_id=session_id)

    async def reflect_session_async(self, issue, session_id):
        """Support bounded asynchronous model analysis without blocking the event loop."""
        result = self.reflect_session(issue, session_id)
        return await result if inspect.isawaitable(result) else result

    async def _await_reflection(self, update, session_id):
        return self._persist_reflection(await update, session_id)

    def _commit_knowledge_update(self, desc, weights, *, source_id=None):
        proposal = StrategyProposal(logic_description=desc, prompt_weights=weights)
        desc = proposal.logic_description
        encoded = json.dumps(proposal.prompt_weights, allow_nan=False)
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if source_id is not None:
                existing = connection.execute(
                    "SELECT version_number FROM reflection_sources WHERE source_id = ?", (source_id,)).fetchone()
                if existing:
                    return existing[0]
            version = connection.execute(
                "SELECT COALESCE(MAX(version_number), 0) + 1 FROM knowledge_updates"
            ).fetchone()[0]
            connection.execute(
                "INSERT INTO knowledge_updates "
                "(applied_at, version_number, logic_description, prompt_weights) VALUES (?, ?, ?, ?)",
                (time.time(), version, desc, encoded))
            if source_id is not None:
                connection.execute("INSERT INTO reflection_sources VALUES (?, ?)", (source_id, version))
                Vault._record(connection, SignalPulse(source_agent="evolution", action_type="REFLECTION",
                             payload={"session_id": source_id, "version_number": version}))
        return version
