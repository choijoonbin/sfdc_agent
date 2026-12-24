import asyncio
import itertools
import os
from pathlib import Path
import signal
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sfdc_agent.kiro_mcp import KiroMcpReader
from sfdc_agent.kiro_processes import OwnedProcesses, Process, ProcessCleanupError


LEADER = 999_999_991
LATE = subprocess.TimeoutExpired('/bin/ps', 1)
FAILED = subprocess.CalledProcessError(1, '/bin/ps')


def row(birth='Thu Dec 24 10:00:00 2026'):
    return Process(LEADER, os.getpid(), LEADER, os.getuid(), 'S', birth, '/fixture/kiro')


class ProcessObservationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def owned(self, *snapshots, returncode=None):
        self.snapshot = self.enterContext(patch('sfdc_agent.kiro_processes._snapshot', side_effect=list(snapshots)))
        return OwnedProcesses(SimpleNamespace(pid=LEADER, returncode=returncode), self.root / 'work')

    async def test_sampling_tolerates_only_an_interrupted_series_of_missed_snapshots(self):
        owned = self.owned(LATE, FAILED, [row()], LATE, OSError('fork'), [row()], LATE, LATE, LATE)
        for _ in range(8):
            await owned.sample()
        self.assertEqual(owned.known, {LEADER: row().identity})
        with self.assertRaises(ProcessCleanupError):
            await owned.sample()

    async def test_sampling_never_tolerates_a_replaced_process_identity(self):
        owned = self.owned([row()], [row(birth='Thu Dec 24 11:00:00 2026')])
        await owned.sample()
        owned._private_executable = lambda _row: True
        with self.assertRaisesRegex(ProcessCleanupError, 'KIRO_PROCESS_IDENTITY_CHANGED'):
            await owned.sample()

    async def test_cleanup_repeats_a_missed_observation_until_it_is_answered(self):
        owned = self.owned(LATE, FAILED, [], LATE, LATE, [], returncode=0)
        await owned.quiesce()
        self.assertEqual(self.snapshot.call_count, 6, 'Both required observations must be answered')

    async def test_cleanup_fails_closed_when_any_observation_stays_unanswered(self):
        for answered in ([], [[]]):
            with self.subTest(answered=len(answered)):
                owned = self.owned(*answered, LATE, FAILED, LATE, [], [], returncode=0)
                with self.assertRaisesRegex(ProcessCleanupError, 'KIRO_PROCESS_METADATA_UNAVAILABLE'):
                    await owned.quiesce()
                self.assertEqual(self.snapshot.call_count, len(answered) + 3)

    async def test_late_cleanup_observation_cannot_hide_a_surviving_process(self):
        owned = self.owned()
        self.snapshot.side_effect = itertools.chain([LATE], itertools.repeat([row()]))
        with patch('sfdc_agent.kiro_processes.os.kill') as kill:
            with self.assertRaisesRegex(ProcessCleanupError, 'KIRO_OWNED_PROCESS_STILL_RUNNING'):
                await owned.quiesce()
        self.assertEqual([call.args for call in kill.call_args_list], [(LEADER, signal.SIGTERM), (LEADER, signal.SIGKILL)])

    async def test_quiet_mcp_reader_survives_one_late_sample(self):
        reader = KiroMcpReader(home=self.root, work=self.root / 'work', server='figma_fixture', file_key='FixtureFile',
                               node_id='1:2', key='PRIVATE_FIXTURE_KEY')
        stdout = asyncio.StreamReader()
        reader._process = SimpleNamespace(pid=LEADER, returncode=None, stdout=stdout)
        reader._owned = self.owned(LATE)
        loop = asyncio.get_running_loop()
        def late():
            loop.call_soon_threadsafe(stdout.feed_data, b'{"jsonrpc":"2.0","id":1}\n')
            raise LATE
        self.snapshot.side_effect = late
        self.assertEqual(await reader._read(), {'jsonrpc': '2.0', 'id': 1})
        self.assertEqual(self.snapshot.call_count, 1)


if __name__ == '__main__':
    unittest.main()
