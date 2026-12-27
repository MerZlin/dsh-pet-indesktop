"""agent 干活播报（progress persona）的成本实测：token 增量 + 本地渲染/校验开销。

用法（仓库根目录）：``python tools/progress_persona_cost.py``
纯本地：无网络、无 Qt、不读配置，只量提示词字数与本模块的 CPU 成本。
报告：docs/PR-REPORT-AGENT-PROGRESS-PERSONA-2026-10-24.md §四。
"""
import sys
import time

sys.path.insert(0, '.')
from pet.chat import agent_progress as ap
from pet.chat import agent_tools as at

print('VOICE_PROTOCOL chars:', len(at.VOICE_PROTOCOL))
print('FEIDA_YU_STYLE chars:', len(ap.FEIDA_YU_STYLE))
# 真正追加到 planner 提示词里的是这一整块（块前空行 + 协议段 + 块内换行 + 角色卡），
# 所以增量 = 202 + 281 + 3，不是两块文本之和 483。
voice_block = f'\n\n{at.VOICE_PROTOCOL}\n{ap.FEIDA_YU_STYLE}'
added = len(voice_block)
print('added input chars per planner request (voice block):', added)
for rounds in (1, 2, 3, 5):
    print(f'  rounds={rounds}: {added * rounds} chars added input '
          f'(approx {int(added * rounds * 0.7)}-{added * rounds} tokens, CJK 0.7-1 token/char)')

# 输出增量：一句 public_status
samples = ['桌面那格抽屉我先扒拉一下（才不是想干活呢）', '就一张纸条，本肥鱼勉为其难读一下', '没找到那页纸，换个抽屉翻']
print('voice samples chars:', [len(s) for s in samples],
      '/ cap', ap.STATUS_MAX_CHARS, '/ aside cap', ap.STATUS_ASIDE_MAX_CHARS)

# 本地渲染成本
N = 5000
narr = ap.ProgressNarrator()
progresses = []
for index in range(N):
    tool = ('fs_read', 'fs_list', 'web_search', 'exec_shell', 'memory_remember')[index % 5]
    args = {'path': f'C:/Users/me/Desktop/dir{index}/file{index}.txt',
            'query': '国庆放假安排' * 3, 'recipe_id': 'git_status'}
    progresses.append(ap.start_progress(tool, args))
    progresses.append(ap.result_progress(tool, args, ok=index % 7 != 0,
                                         code='fs_not_found' if index % 7 == 0 else '',
                                         detail='找到 3 条结果' if index % 3 == 0 else ''))
started = time.perf_counter()
lines = 0
for progress in progresses:
    lines += len(narr.narrate(progress))
elapsed = (time.perf_counter() - started) * 1000.0
print(f'render: {len(progresses)} events -> {lines} lines in {elapsed:.1f} ms '
      f'({elapsed / len(progresses) * 1000:.1f} us/event)')

# 校验成本（含角色卡 16 字窗口回声检测）
candidates = ['桌面那格抽屉我先扒拉一下（才不是想干活呢）', '就一张纸条，本肥鱼勉为其难读一下',
              '海底咖啡馆的灯我调亮了']
started = time.perf_counter()
for _ in range(5000):
    for text in candidates:
        ap.validate_public_status(text, guard=('海底咖啡馆',))
elapsed = (time.perf_counter() - started) * 1000.0
print(f'validate: {5000 * len(candidates)} calls in {elapsed:.1f} ms '
      f'({elapsed / (5000 * len(candidates)) * 1000:.1f} us/call)')

# planner 提示词长度增量（真实注册表）
registry = at.ToolRegistry(at._fs_tools(('C:/Users/me/Desktop',)) + at._memory_tools('m.json'))
prompt = at.planner_prompt(registry)
print('planner_prompt chars:', len(prompt),
      '| style card inside:', ap.FEIDA_YU_STYLE in prompt)
print('voice block inside prompt:', voice_block in prompt,
      '| block chars:', len(voice_block),
      '| prompt without block:', len(prompt.replace(voice_block, '', 1)))
