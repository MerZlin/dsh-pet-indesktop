"""Child process used only by the C4 accepted-before-bind crash test."""
import json
import os
from pathlib import Path
import sys

from pet.assistant.attachment_store import AttachmentLedger
from pet.config import Config
from tests.test_harness_digest_delivery import _open, _send

root = Path(sys.argv[1])
config = Config(base=root / 'config-root')
signal_path = root / 'prebind.json'


def _die(code):
    """在这里终止进程，且**不做任何用户态 teardown**——这正是本用例要模拟的那一下。

    Windows 上 `os._exit` 走 `_exit` → `ExitProcess`，会给每个已加载 DLL 发
    `DLL_PROCESS_DETACH`；Qt/shiboken 的静态析构就在这条路上跑，而此刻 harness 的
    reader / heartbeat / stderr 线程仍在飞、面板的控件也还活着，交叠一次就是
    `0xC0000005`（偶发，退出码不再是 77）。`os.kill(os.getpid(), code)` 在 Windows 上
    走 `TerminateProcess`：退出码原样是 code，一条 teardown 都不执行。POSIX 上同一次
    调用是"发信号"，所以那边仍用 `os._exit`。与 `tests/test_assistant_k6b1_crash.py`
    的 `_die` 同一条规则、同一个理由。
    """
    if sys.platform == 'win32':
        os.kill(os.getpid(), code)
    else:
        os._exit(code)


def intercept(ledger, turn_id, anchor, **kwargs):
    assert len(anchor) == 5 and ledger.turns(), (turn_id, anchor)
    signal_path.write_text(json.dumps({'anchor': anchor, 'ledger': str(ledger.path)}),
                           encoding='utf-8')
    _die(77)


AttachmentLedger.bind_harness = intercept
with _open(config) as (panel, _lane):
    file = root / 'workspace/kill-attachment.txt'
    assert panel.add_attachments([file]) == [file]
    _send(panel, '  已受理未绑锚🙂  ')
raise RuntimeError('did not reach the accepted attachment bind boundary')
