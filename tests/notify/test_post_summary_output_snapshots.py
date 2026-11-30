"""Fixed non-summary snapshots around post summaries on all four outputs."""
from adapters.discord.cards import _zones as discord_zones
from adapters.lineworks.cards import _face_nodes as lineworks_face_nodes
from adapters.slack.presentation import render_parts


def _parts():
    return {
        'containers': [
            {'type': 'heading', 'text': '💬 合成 花子'},
            {'type': 'text', 'rule': True, 'text': '10-01 09:00 合成看護師'},
            {'type': 'text', 'text': '📋 要約\n・合成要約行A'},
            {'type': 'text', 'rule': True, 'text': '10-01 09:05 合成ケアマネ'},
            {'type': 'text', 'text': '📋 要約\n・合成要約行B'},
        ],
        'footer': [{'type': 'text', 'text': 'MCSで開く https://mcs.invalid/p/1'}],
        'slack': {'face_posts': [
            {'at': 1, 'original': '合成原文A', 'stamps': ['スタンプ 👍1']},
            {'at': 3, 'original': '合成原文B', 'stamps': ['スタンプ ✅1']},
        ]},
        'discord': {'face_posts': [
            {'at': 1, 'original': '合成原文A', 'stamps': ['スタンプ 👍1']},
            {'at': 3, 'original': '合成原文B', 'stamps': ['スタンプ ✅1']},
        ]},
    }


def _lineworks_shape(node):
    if node.get('type') == 'separator':
        return {'type': 'separator'}
    return {'type': node.get('type'), 'text': node.get('text'), 'weight': node.get('weight'),
            'size': node.get('size')}


def test_slack_non_summary_frame_is_fixed():
    blocks = render_parts(_parts(), card_kind='thread')
    shape = []
    for block in blocks:
        if block['type'] == 'section' and block['text']['text'].startswith('📋 要約'):
            shape.append({'type': 'summary-section'})
        elif block['type'] == 'context':
            shape.append({'type': 'context', 'text': ''.join(
                item.get('text', '') for item in block.get('elements', []))})
        elif block['type'] == 'container':
            shape.append({'type': 'original-container',
                          'title': block['title']['text'],
                          'original': '\n'.join(child['text']['text'] for child in block['child_blocks'])})
        elif block['type'] in {'header', 'divider'}:
            shape.append({'type': block['type'],
                          'text': block.get('text', {}).get('text')})
        elif block['type'] == 'section':
            shape.append({'type': 'section', 'text': block['text']['text']})
        else:
            shape.append({'type': block['type']})
    assert shape == [
        {'type': 'header', 'text': '💬 合成 花子'},
        {'type': 'divider', 'text': None},
        {'type': 'context', 'text': '10-01 09:00 合成看護師'},
        {'type': 'summary-section'},
        {'type': 'original-container', 'title': '原文（5字）', 'original': '合成原文A'},
        {'type': 'divider', 'text': None},
        {'type': 'context', 'text': '10-01 09:05 合成ケアマネ'},
        {'type': 'summary-section'},
        {'type': 'original-container', 'title': '原文（5字）', 'original': '合成原文B'},
        {'type': 'divider', 'text': None},
        {'type': 'context', 'text': '<https://mcs.invalid/p/1|MCSで開く>'},
        {'type': 'context', 'text': '10-01 09:00 合成看護師\nスタンプ 👍1'},
        {'type': 'context', 'text': '10-01 09:05 合成ケアマネ\nスタンプ ✅1'},
    ]


def test_discord_non_summary_zones_are_fixed():
    zones, footer = discord_zones({'kind': 'thread', 'parts': _parts()}, lambda text: text, face=True)
    normalized = [[('<SUMMARY>' if isinstance(row, str) and row.startswith('📋 要約') else row)
                   for row in zone] for zone in zones]
    assert normalized == [
        ['## 💬 合成 花子'],
        ['-# 10-01 09:00 合成看護師', '<SUMMARY>', '-# スタンプ 👍1', '-# 原文', '> 合成原文A'],
        ['-# 10-01 09:05 合成ケアマネ', '<SUMMARY>', '-# スタンプ ✅1', '-# 原文', '> 合成原文B'],
    ]
    assert footer == ['-# MCSで開く https://mcs.invalid/p/1']


def test_lineworks_non_summary_frame_is_fixed():
    posts = [
        {'at': 1, 'original': '合成原文A', 'stamps': ['スタンプ 👍1']},
        {'at': 3, 'original': '合成原文B', 'stamps': ['スタンプ ✅1']},
    ]
    nodes = [_lineworks_shape(node) for node in lineworks_face_nodes(_parts(), posts)]
    normalized = [dict(node, text='<SUMMARY>') if node.get('text', '').startswith('📋 要約') else node
                  for node in nodes]
    assert normalized == [
        {'type': 'text', 'text': '💬 合成 花子', 'weight': 'bold', 'size': 'lg'},
        {'type': 'separator'},
        {'type': 'text', 'text': '10-01 09:00 合成看護師', 'weight': None, 'size': 'xs'},
        {'type': 'text', 'text': '<SUMMARY>', 'weight': None, 'size': None},
        {'type': 'text', 'text': 'スタンプ 👍1', 'weight': None, 'size': None},
        {'type': 'text', 'text': '📄 原文', 'weight': None, 'size': None},
        {'type': 'text', 'text': '合成原文A', 'weight': None, 'size': None},
        {'type': 'separator'},
        {'type': 'text', 'text': '10-01 09:05 合成ケアマネ', 'weight': None, 'size': 'xs'},
        {'type': 'text', 'text': '<SUMMARY>', 'weight': None, 'size': None},
        {'type': 'text', 'text': 'スタンプ ✅1', 'weight': None, 'size': None},
        {'type': 'text', 'text': '📄 原文', 'weight': None, 'size': None},
        {'type': 'text', 'text': '合成原文B', 'weight': None, 'size': None},
        {'type': 'text', 'text': 'MCSで開く https://mcs.invalid/p/1', 'weight': None, 'size': None},
    ]
