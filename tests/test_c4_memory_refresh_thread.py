from threading import Event, get_ident

from pet.assistant import memory_page
from pet.assistant.harness_config import HarnessConfigLink
from pet.harness_client import HarnessClient
from tests.test_assistant_harness_sessions import _pump, app
from tests.test_harness_client_support import harness_binary, isolated, write_script


def test_fact_notice_reads_authority_off_gui_thread(tmp_path, monkeypatch):
    gui = get_ident()
    started = Event()
    seen = []
    with isolated(tmp_path), HarnessClient.open_stdio(str(tmp_path / 'store'), binary=str(harness_binary()),
            script=str(write_script(tmp_path, [])), extra_args=['--workspace-id', 'workspace:c4']) as client:
        page = memory_page.MemoryPage(HarnessConfigLink(lambda: client), workspace_id='workspace:c4')
        widget = memory_page.MemoryWidget(page)
        try:
            widget.widget.show()
            app.processEvents()
            request = client._request

            def observed(method, *args, **kwargs):
                if method == 'memory.query':
                    seen.append(get_ident())
                    started.set()
                return request(method, *args, **kwargs)

            monkeypatch.setattr(client, '_request', observed)
            client.call('memory.mutate', {'operation': 'add', 'mutationId': 'mutation:c4-refresh',
                                          'draft': {'scope': 'workspace', 'scopeId': 'workspace:c4', 'kind': 'fact',
                                                    'origin': 'explicit_user', 'text': 'new authority row'}})
            widget.refresh_facts_if_visible()
            assert _pump(lambda: started.is_set() and any('new authority row' == row.text for row in page.rows()),
                         budget=8)
            assert seen and all(worker != gui for worker in seen)
        finally:
            widget.widget.close()
            widget.widget.deleteLater()
