# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Queue consumption and intent-row claims of the processing Supervisor.

Waiting periods are never slept through: a retry or a recheck is made due by
ageing the stored report, and a Scope that must not run is asserted after
further scans have read its row.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

import pytest
from sqlalchemy import event

from powercontext.builtin.persistence.errors import (
    ArtifactProcessingClaimLostError,
    ArtifactProcessingLeadershipLostError,
)
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository, ProcessingReport
from powercontext.builtin.persistence.supervision import database_utc_now
from powercontext.builtin.runtime import artifact_processing as processing
from powercontext.builtin.runtime.artifact_processing import ArtifactProcessingBinding, ArtifactProcessingSupervisor
from powercontext.builtin.runtime.processing_contracts import ArtifactProcessingBlock
from powercontext.builtin.runtime.processing_queue import InMemoryArtifactProcessingQueue
from tests.builtin.runtime.test_processing_scheduler import (
    _elapse,
    _intent,
    _Launcher,
    _ObservedIntents,
    _profile,
    _request,
    _schedule,
    _wait,
    _wait_scan_finished,
)
from tests.processing_claims import claim_intent, expire_claim

BINDING = "memory-binding"
RETRY_SECONDS = 3600
OTHER_WORKER = "worker-of-another-node"
SUCCESSOR = "worker-of-the-successor"


class _SharedQueue(InMemoryArtifactProcessingQueue):
    """Stands for a queue that several nodes pop: the Supervisors of one test hold the same object."""

    shared = True

    def __init__(self) -> None:
        super().__init__()
        self.largest = 0

    async def put(self, binding_name, items, put_at):
        await super().put(binding_name, items, put_at)
        self.largest = max(self.largest, await self.size(binding_name))


def _supervisor(profile, launcher, **options):
    binding = options.pop("binding", None) or ArtifactProcessingBinding(BINDING, "memory", launcher)
    options.setdefault("lease_mode", "single-process")
    return ArtifactProcessingSupervisor(
        database=profile.database,
        bindings=(binding,),
        oceanbase_tick_seconds=0.01,
        pop_interval_seconds=0.01,
        retry_base_seconds=RETRY_SECONDS,
        retry_cap_seconds=RETRY_SECONDS,
        retry_jitter=lambda *_: 1,
        **options,
    )


async def _expire(database, scope):
    async with database.transaction() as connection:
        await expire_claim(connection, scope, BINDING)


async def _fail(_work):
    raise RuntimeError


def test_node_without_the_term_runs_what_a_shared_queue_holds(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "shared-queue") as profile:
            for scope in ("a", "b"):
                await _request(profile.database, BINDING, scope)
            queue = _SharedQueue()
            hold = asyncio.Event()
            master_launcher = _Launcher(profile.database, gates={"a": hold, "b": hold})
            worker_launcher = _Launcher(profile.database)
            worker_intents = _ObservedIntents()
            async with _supervisor(profile, master_launcher, lease_mode="oceanbase", queue=queue) as master:
                # The master node's only slot is taken; the other Scope waits in the queue.
                await _wait(lambda: len(master_launcher.assignments) == 1)
                async with _supervisor(
                    profile, worker_launcher, lease_mode="oceanbase", queue=queue, intents=worker_intents
                ) as worker:
                    await _wait(lambda: worker.family_status["memory"]["completed"] == 1)
                    assert worker.family_status["memory"]["supervisor_role"] == "standby"
                    assert master.family_status["memory"]["supervisor_role"] == "leader"
                    # It consumed without scanning or putting anything itself.
                    assert worker_intents.request_scans == 0
                    taken = master_launcher.assignments[0].scope_id
                    assert [work.scope_id for work in worker_launcher.assignments] == [
                        scope for scope in ("a", "b") if scope != taken
                    ]
                    hold.set()
                    await _wait(lambda: master.family_status["memory"]["completed"] == 1)
                    assert len(master_launcher.assignments) == 1
            for scope in ("a", "b"):
                row = await _schedule(profile.database, BINDING, scope)
                assert row.handled_generation == 1 and row.claim_token is None

    asyncio.run(scenario())


def test_claim_of_another_node_is_respected_until_it_expires(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "foreign-claim") as profile:
            await _request(profile.database, BINDING, "scope")
            async with profile.database.transaction() as connection:
                await claim_intent(connection, "scope", BINDING, OTHER_WORKER)
            gate = asyncio.Event()
            launcher = _Launcher(profile.database, gates={"scope": gate})
            observed = _ObservedIntents()
            # A shared queue: the new term must not assume that earlier claims have no Worker.
            async with _supervisor(profile, launcher, queue=_SharedQueue(), intents=observed) as supervisor:
                await observed.more_request_scans()
                assert not launcher.assignments
                assert supervisor.family_status["memory"]["ready"] == 0
                assert (await _schedule(profile.database, BINDING, "scope")).claim_token == OTHER_WORKER

                await _expire(profile.database, "scope")
                await _wait(lambda: len(launcher.assignments) == 1)
                successor = launcher.assignments[0].worker_id
                assert (await _schedule(profile.database, BINDING, "scope")).claim_token == successor
                # The replaced holder can no longer commit, although it never learned that it was replaced.
                async with profile.database.transaction() as connection:
                    with pytest.raises(ArtifactProcessingClaimLostError):
                        await ArtifactProcessingIntentRepository().require_claim(
                            connection, "scope", BINDING, OTHER_WORKER
                        )
                gate.set()
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)

    asyncio.run(scenario())


def test_message_put_before_the_report_changed_is_dropped(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "stale-message") as profile:
            await _request(profile.database, BINDING, "scope")
            launcher = _Launcher(profile.database)
            supervisor = _supervisor(profile, launcher)
            await supervisor._acquire()
            state = supervisor._families[BINDING]
            intents = ArtifactProcessingIntentRepository()
            try:
                await supervisor._produce(state)
                assert state.queue_size == 1
                # While the message waits, another invocation of the Scope fails and reports.
                async with profile.database.transaction() as connection:
                    await claim_intent(connection, "scope", BINDING, "other-worker")
                async with profile.database.transaction() as connection:
                    await intents.release(
                        connection,
                        "scope",
                        BINDING,
                        "other-worker",
                        report=ProcessingReport(
                            category="failure",
                            failures=1,
                            failed_at=await database_utc_now(connection),
                            request_generation=1,
                            error_code="RuntimeError",
                            stage="worker",
                        ),
                    )
                await supervisor._consume(state)
                assert not launcher.assignments and not state.running
                row = await _schedule(profile.database, BINDING, "scope")
                assert row.claim_token is None and row.report.failures == 1
                # The next scan decides from the new report: the Scope is in backoff and is not put.
                await supervisor._produce(state)
                await supervisor._consume(state)
                assert not launcher.assignments
            finally:
                await supervisor._lose_leadership()

    asyncio.run(scenario())


def test_produce_keeps_the_queue_within_its_limit(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "queue-limit") as profile:
            scopes = tuple(f"scope-{number}" for number in range(7))
            for scope in scopes:
                await _request(profile.database, BINDING, scope)
            queue = _SharedQueue()
            launcher = _Launcher(profile.database)
            async with _supervisor(profile, launcher, queue=queue, queue_limit=2) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == len(scopes))
            assert queue.largest <= 2
            assert sorted(work.scope_id for work in launcher.assignments) == list(scopes)

    asyncio.run(scenario())


def test_idle_master_node_scans_without_writing(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "idle-scan") as profile:
            await _request(profile.database, BINDING, "scope", requested=False)
            launcher = _Launcher(profile.database)
            observed = _ObservedIntents()
            binding = ArtifactProcessingBinding(
                BINDING, "memory", launcher, automatic_processing_interval=timedelta(hours=1)
            )
            async with _supervisor(profile, launcher, binding=binding, intents=observed) as supervisor:
                # The first automatic scan admits the Scope; after it nothing is pending or due.
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)
                await _wait_scan_finished(profile.database, BINDING)
                await observed.more_request_scans()
                statements = []

                def capture(_connection, _cursor, statement, _parameters, _context, _executemany):
                    statements.append(statement.upper())

                engine = profile.database.engine.sync_engine
                event.listen(engine, "before_cursor_execute", capture)
                try:
                    await observed.more_request_scans(5)
                finally:
                    event.remove(engine, "before_cursor_execute", capture)
            assert statements
            assert not [
                sql for sql in statements if any(word in sql for word in ("INSERT", "UPDATE", "DELETE", "REPLACE"))
            ]

    asyncio.run(scenario())


def test_memory_queue_term_clears_the_claims_of_earlier_terms(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "term-clears") as profile:
            await _request(profile.database, BINDING, "scope")
            # Left by a process that is gone: with a queue only it could pop, nothing can be running under it.
            async with profile.database.transaction() as connection:
                await claim_intent(connection, "scope", BINDING, "worker-of-an-earlier-term")
            launcher = _Launcher(profile.database)
            async with _supervisor(profile, launcher) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)
            assert (await _intent(profile.database, BINDING, "scope")).handled_generation == 1

    asyncio.run(scenario())


def test_memory_queue_keeps_claims_when_the_same_process_takes_the_term_again(tmp_path):
    class Intents(_ObservedIntents):
        lose_term = False

        async def scan_schedule(self, connection, binding_name, /, **kwargs):
            if self.lose_term:
                self.lose_term = False
                raise ArtifactProcessingLeadershipLostError("global", "holder", 0)
            return await super().scan_schedule(connection, binding_name, **kwargs)

    async def scenario():
        async with _profile(tmp_path, "term-continues") as profile:
            await _request(profile.database, BINDING, "scope")
            gate = asyncio.Event()
            launcher = _Launcher(profile.database, gates={"scope": gate})
            intents = Intents()
            async with _supervisor(profile, launcher, intents=intents) as supervisor:
                await _wait(lambda: len(launcher.assignments) == 1)
                first_term = supervisor.fence
                intents.lose_term = True
                await _wait(lambda: supervisor.fence is not None and supervisor.fence != first_term)
                await intents.more_request_scans()
                # The Worker of the earlier term is still this process's own: it keeps its claim and its slot.
                assert len(launcher.assignments) == 1 and launcher.terminated == []
                assert supervisor.family_status["memory"]["used_workers"] == 1
                row = await _schedule(profile.database, BINDING, "scope")
                assert row.claim_token == launcher.assignments[0].worker_id
                gate.set()
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)
                assert (await _intent(profile.database, BINDING, "scope")).handled_generation == 1
                assert len(launcher.assignments) == 1

    asyncio.run(scenario())


def test_worker_of_a_replaced_term_is_not_cancelled_and_cannot_commit(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "term-replaced") as profile:
            await _request(profile.database, BINDING, "scope")
            gate = asyncio.Event()
            first_launcher = _Launcher(profile.database, gates={"scope": gate})
            first = _supervisor(profile, first_launcher, lease_mode="oceanbase", oceanbase_lease_seconds=0.6)
            try:
                await first.start()
                await _wait(lambda: len(first_launcher.assignments) == 1)
                second_launcher = _Launcher(profile.database)
                # Another process takes the term. Its memory queue cannot reach the first node's Worker,
                # so it clears the claim and runs the Scope itself.
                async with _supervisor(profile, second_launcher) as second:
                    await _wait(lambda: second.family_status["memory"]["completed"] == 1)
                    await _wait(lambda: first.family_status["memory"]["supervisor_role"] == "standby")
                    assert first_launcher.terminated == []
                    assert first.family_status["memory"]["used_workers"] == 1
                    # The first node's Worker reaches its commit only now, and the claim is no longer its own.
                    gate.set()
                    await _wait(lambda: first.family_status["memory"]["used_workers"] == 0)
                    status = first.family_status["memory"]
                    assert status["completed"] == 0 and status["failed"] == 0
                    row = await _schedule(profile.database, BINDING, "scope")
                    assert row.handled_generation == 1 and row.report is None and row.claim_token is None
                    assert len(second_launcher.assignments) == 1
            finally:
                await first.close()

    asyncio.run(scenario())


def test_failure_backoff_survives_a_restart(tmp_path, caplog):
    async def scenario():
        async with _profile(tmp_path, "durable-backoff") as profile:
            await _request(profile.database, BINDING, "scope")
            launcher = _Launcher(profile.database, on_work=_fail)
            async with _supervisor(profile, launcher) as first:
                await _wait(lambda: first.family_status["memory"]["failed"] == 1)
            observed = _ObservedIntents()
            async with _supervisor(profile, launcher, intents=observed) as second:
                await observed.more_request_scans()
                assert len(launcher.assignments) == 1
                assert second.family_status["memory"]["retry_wait"] == 1
                await _elapse(profile.database, BINDING, "scope", RETRY_SECONDS)
                await _wait(lambda: second.family_status["memory"]["failed"] == 1)
                assert len(launcher.assignments) == 2
            retry_counts = [
                record.retry_count
                for record in caplog.records
                if getattr(record, "scope", None) == "scope" and getattr(record, "stage", None) == "worker"
            ]
            # The new process continues the count that the stopped one stored.
            assert retry_counts == [1, 2]

    asyncio.run(scenario())


def test_block_is_checked_again_after_the_interval_or_at_once_for_a_newer_request(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger=processing.__name__)

    async def scenario():
        async with _profile(tmp_path, "block-recheck") as profile:
            await _request(profile.database, BINDING, "scope")
            checks = 0

            async def check(_connection, _scope, _binding):
                nonlocal checks
                checks += 1
                return ArtifactProcessingBlock("0", "topic_memory", "window_attempt_limit")

            launcher = _Launcher(profile.database)
            observed = _ObservedIntents()
            binding = ArtifactProcessingBinding(BINDING, "memory", launcher, work_block=check)
            async with _supervisor(
                profile, launcher, binding=binding, intents=observed, blocked_check_seconds=300
            ) as supervisor:
                await _wait(lambda: checks == 1)
                await observed.more_request_scans()
                assert checks == 1 and supervisor.family_status["memory"]["blocked"] == 1
                await _elapse(profile.database, BINDING, "scope", 240)
                await observed.more_request_scans()
                assert checks == 1
                await _elapse(profile.database, BINDING, "scope", 60)
                await _wait(lambda: checks == 2)
                await observed.more_request_scans()
                assert checks == 2

                await _request(profile.database, BINDING, "scope", dirty=False)
                await _wait(lambda: checks == 3)
                # The request that was just checked does not count as newer a second time.
                await observed.more_request_scans()
                assert checks == 3

                assert not launcher.assignments
                assert supervisor.family_status["memory"]["failed"] == 0
                row = await _schedule(profile.database, BINDING, "scope")
                assert row.claim_token is None and row.handled_generation == 0
                assert (row.report.category, row.report.failures, row.report.request_generation) == ("blocked", 0, 2)
            blocked = [r for r in caplog.records if getattr(r, "event", None) == "artifact_processing.blocked"]
            assert len(blocked) == 1

    asyncio.run(scenario())


def test_claim_stays_until_it_expires_when_the_failure_report_cannot_be_written(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger=processing.__name__)

    class Intents(_ObservedIntents):
        async def release(self, *args, **kwargs):
            raise OSError

    async def scenario():
        async with _profile(tmp_path, "release-failure") as profile:
            await _request(profile.database, BINDING, "scope")
            launcher = _Launcher(profile.database, on_work=_fail)
            observed = Intents()
            async with _supervisor(profile, launcher, intents=observed) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["failed"] == 1)
                await observed.more_request_scans()
                # Ending the claim without the report would let the failed Scope skip its backoff.
                assert len(launcher.assignments) == 1
                assert supervisor.family_status["memory"]["used_workers"] == 0
                row = await _schedule(profile.database, BINDING, "scope")
                assert row.claim_token == launcher.assignments[0].worker_id and row.report is None
                events = [
                    r for r in caplog.records if getattr(r, "event", None) == "artifact_processing.claim_release_failed"
                ]
                assert len(events) == 1 and events[0].scope == "scope"

                await _expire(profile.database, "scope")
                await _wait(lambda: len(launcher.assignments) == 2)

    asyncio.run(scenario())


def test_failure_callback_is_kept_only_while_the_claim_is_held(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "failure-callback") as profile:
            for scope in ("kept", "lost"):
                await _request(profile.database, BINDING, scope)
            intents = ArtifactProcessingIntentRepository()

            async def record_failure(connection, scope, binding, _code):
                # A domain write of the claim holder, made before the intent row is locked.
                await intents.mark_dirty(connection, f"{scope}-evidence", binding)

            gate = asyncio.Event()
            launcher = _Launcher(profile.database, on_work=_fail, gates={"kept": gate, "lost": gate})
            binding = ArtifactProcessingBinding(BINDING, "memory", launcher, max_workers=2, work_failure=record_failure)
            async with _supervisor(profile, launcher, binding=binding, queue=_SharedQueue()) as supervisor:
                await _wait(lambda: len(launcher.assignments) == 2)
                # Another node takes one Scope over while its first Worker is still running.
                await _expire(profile.database, "lost")
                async with profile.database.transaction() as connection:
                    await claim_intent(connection, "lost", BINDING, SUCCESSOR)
                gate.set()
                await _wait(lambda: supervisor.family_status["memory"]["used_workers"] == 0)

                assert await _intent(profile.database, BINDING, "kept-evidence") is not None
                kept = await _schedule(profile.database, BINDING, "kept")
                assert kept.claim_token is None and kept.report.failures == 1
                # The late failure must not touch what the successor's attempt now owns.
                assert await _intent(profile.database, BINDING, "lost-evidence") is None
                lost = await _schedule(profile.database, BINDING, "lost")
                assert lost.claim_token == SUCCESSOR and lost.report is None

    asyncio.run(scenario())
