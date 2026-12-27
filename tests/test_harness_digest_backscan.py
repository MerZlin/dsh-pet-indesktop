import os
from pathlib import Path
from shutil import copytree

import pytest

from pet.assistant import harness_digest
from pet.harness_client import HarnessClient
from tests.test_harness_client_support import child_env, harness_binary, isolated, make_identity, write_script


def test_bounded_backscan_can_leave_the_head_page_on_later_sends(tmp_path):
    fixture = os.getenv('C4_BACKSCAN_FIXTURE')
    if not fixture or not harness_binary():
        pytest.skip('requires native 100-source fixture and isolated Harness')
    root = tmp_path / 'store'
    copytree(Path(fixture), root)
    script = write_script(tmp_path, [])
    identity = make_identity('session:c4-benchmark')
    with isolated(tmp_path), HarnessClient.open_stdio(str(root), env=child_env(tmp_path), script=str(script),
                         approval='allow', extra_args=['--workspace-id', 'workspace:c4']) as client:
        head, cursor, authority = harness_digest._references(client, identity, paged=True)
        assert authority['available'] and cursor and len(head) == harness_digest.PAGE_REQUEST
        last = None
        for _ in range(12):
            block = harness_digest.render(client, identity)
            assert block
            boundary = harness_digest._cache_boundary(authority)
            _, state = harness_digest._tier_store(client, identity).load(boundary)
            current = state['next']
            if last is not None:
                assert current <= last
            last = current
            if current == 1:
                break
        assert last < cursor
        assert any(item['sequence'] < cursor for item in state['rows'].values())
