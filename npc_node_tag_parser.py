"""NPC 标签解析器：从模型输出解析全部标签，按 tag 名分支，返回结构化数据。"""
import re

from constants import ALL_INTENT_KINDS


def _parse_state_tags(full):
    res = {'affection': None, 'mood': '', 'fears_add': [], 'fears_remove': [],
           'desires_add': [], 'desires_remove': [], 'contradictions_add': [], 'contradictions_remove': [],
           'perspective': '', 'beliefs_add': [], 'beliefs_remove': [],
           'facts_add': [], 'facts_remove': [],
           'secrets': [], 'secrets_remove': [], 'forbidden_add': [], 'forbidden_remove': [],
           'weakness_add': [], 'weakness_remove': [], 'reveal': [], 'key_memory': [],
           'core_drive_add': [], 'core_drive_remove': [],
           'self_interest': None, 'moral_boundary': None, 'attachment': None}
    def _grab(tag):
        out = []
        for m in re.finditer(r'[\[【(（]\s*' + tag + r'\s*[:：]\s*([^\]】)）]+)[\]】)）]', full, re.I):
            v = m.group(1).strip()
            if v:
                out.append(v)
        return out
    ms = re.search(r'[\[【(（]\s*affection\s*[:：]\s*([+-]?\d+\.?\d*)\s*[\]】)）]', full, re.I)
    if ms:
        try:
            res['affection'] = int(float(ms.group(1)))
        except ValueError:
            pass
    mm = re.search(r'[\[【(（]\s*mood\s*[:：]\s*([^\]】)）]+)[\]】)）]', full, re.I)
    if mm:
        res['mood'] = mm.group(1).strip()
    for v in _grab('fears'):
        if v.startswith('+') or v.startswith('add:'):
            res['fears_add'].append(v.lstrip('+').replace('add:', '').strip())
        elif v.startswith('-') or v.startswith('remove:'):
            res['fears_remove'].append(v.lstrip('-').replace('remove:', '').strip())
        else:
            res['fears_add'].append(v)
    for v in _grab('desires'):
        if v.startswith('+') or v.startswith('add:'):
            res['desires_add'].append(v.lstrip('+').replace('add:', '').strip())
        elif v.startswith('-') or v.startswith('remove:'):
            res['desires_remove'].append(v.lstrip('-').replace('remove:', '').strip())
        else:
            res['desires_add'].append(v)
    for v in _grab('contradictions'):
        if v.startswith('+') or v.startswith('add:'):
            res['contradictions_add'].append(v.lstrip('+').replace('add:', '').strip())
        elif v.startswith('-') or v.startswith('remove:'):
            res['contradictions_remove'].append(v.lstrip('-').replace('remove:', '').strip())
        else:
            res['contradictions_add'].append(v)
    mp = re.search(r'[\[【(（]\s*perspective\s*[:：]\s*([^\]】)）]+)[\]】)）]', full, re.I)
    if mp:
        res['perspective'] = mp.group(1).strip()
    for v in _grab('belief'):
        if v.startswith('-') or v.startswith('remove:'):
            res['beliefs_remove'].append(v.lstrip('-').replace('remove:', '').strip())
            continue
        val = v.lstrip('+').replace('add:', '').strip()
        _content = val
        _conf = 50
        if '|' in val:
            parts = [p.strip() for p in val.split('|')]
            _content = parts[0]
            if len(parts) > 1:
                try:
                    _conf = int(float(parts[1]))
                except (TypeError, ValueError):
                    _conf = 50
        else:
            m = re.match(r'^(.*)\s+(\d+(?:\.\d+)?)\s*$', val)
            if m:
                _content = m.group(1).strip()
                try:
                    _conf = int(float(m.group(2)))
                except (TypeError, ValueError):
                    _conf = 50
        if _content:
            res['beliefs_add'].append((_content, max(0, min(100, _conf))))
    for v in _grab('fact'):
        if v.startswith('+') or v.startswith('add:'):
            res['facts_add'].append(v.lstrip('+').replace('add:', '').strip())
        elif v.startswith('-') or v.startswith('remove:'):
            res['facts_remove'].append(v.lstrip('-').replace('remove:', '').strip())
        else:
            res['facts_add'].append(v)
    for v in _grab('secret'):
        if v.startswith('-') or v.startswith('remove:'):
            res['secrets_remove'].append(v.lstrip('-').replace('remove:', '').strip())
        else:
            val = v.lstrip('+').replace('add:', '').strip()
            parts = [p.strip() for p in val.split('|')]
            content = parts[0] if parts else ''
            rc = parts[1] if len(parts) > 1 else ''
            kb_raw = parts[2] if len(parts) > 2 else ''
            kb = [x.strip() for x in kb_raw.split(',') if x.strip()] if kb_raw else []
            if content:
                res['secrets'].append({'content': content, 'reveal_condition': rc, 'known_by': kb})
    for v in _grab('forbidden'):
        if v.startswith('-') or v.startswith('remove:'):
            res['forbidden_remove'].append(v.lstrip('-').replace('remove:', '').strip())
        else:
            val = v.lstrip('+').replace('add:', '').strip()
            parts = [p.strip() for p in val.split('|')]
            content = parts[0] if parts else ''
            reason = parts[1] if len(parts) > 1 else ''
            if content:
                res['forbidden_add'].append({'content': content, 'reason': reason if reason else '不愿透露'})
    for v in _grab('weakness_add'):
        if v:
            res['weakness_add'].append(v)
    for v in _grab('weakness_remove'):
        if v:
            res['weakness_remove'].append(v)
    for v in _grab('core_drive'):
        if v.startswith('-') or v.startswith('remove:'):
            res['core_drive_remove'].append(v.lstrip('-').replace('remove:', '').strip())
        else:
            val = v.lstrip('+').replace('add:', '').strip()
            if val:
                res['core_drive_add'].append(val)
    for v in _grab('reveal'):
        if v:
            res['reveal'].append(v)
    for v in _grab('key_memory'):
        if v:
            res['key_memory'].append(v)
    for tag in ('self_interest', 'moral_boundary', 'attachment'):
        ms = re.search(r'[\[【(（]\s*' + tag + r'\s*[:：]\s*([+-]?\d+\.?\d*)\s*[\]】)）]', full, re.I)
        if ms:
            try:
                res[tag] = float(ms.group(1))
            except ValueError:
                pass
    return res


def parse_npc_tags(full):
    """从模型输出解析全部标签，返回 dict：content + weakness_hit + surrender_items + intent + state_tags。"""
    main_raw = full.strip()
    content = main_raw

    # weakness hit (only hit, no miss)
    weakness_hit = None
    m_w = re.search(r'[\[【(（]\s*weakness\s*[:：]\s*(hit)\s*[\]】)）]', full, re.I)
    if m_w:
        weakness_hit = True

    # surrender
    surrender_items = []
    m_s = re.search(r'[\[【(（]\s*surrender\s*[:：]\s*([^\]】)）]+)[\]】)）]', full, re.I)
    if m_s:
        surrender_items = [x.strip() for x in re.split(r'[,，、\s]+', m_s.group(1)) if x.strip()]

    # intent (tail)
    intent = None
    m_int = re.search(r'[\[【(（]\s*intent\s*[:：]\s*([^\]】)）]+)[\]】)）]', full, re.I)
    if m_int:
        parts = [x.strip() for x in re.split(r'[|｜]', m_int.group(1))]
        if parts and parts[0]:
            _kind = parts[0].lower()
            if _kind in ALL_INTENT_KINDS:
                intent = {'kind': _kind, 'target': parts[1] if len(parts) > 1 else '', 'detail': parts[2] if len(parts) > 2 else ''}
    if not intent:
        intent = {'kind': 'idle', 'target': '', 'detail': ''}

    # strip all tags from content
    for _tag in ('weakness', 'surrender', 'intent',
                 'affection', 'mood', 'fears', 'desires', 'contradictions', 'perspective', 'belief', 'fact',
                  'secret', 'forbidden', 'weakness_add', 'weakness_remove', 'reveal', 'key_memory',
                  'self_interest', 'moral_boundary', 'attachment', 'core_drive'):
        content = re.sub(r'[\[【(（]\s*' + _tag + r'\s*[:：][^\]】)）\n]*[\]】)）]', '', content, flags=re.I)
    content = re.sub(r'[\[【][^\]】]*$', '', content).strip()
    if not content:
        content = '（没有说话。）'

    state_tags = _parse_state_tags(full)
    return {
        'content': content,
        'weakness_hit': weakness_hit,
        'surrender_items': surrender_items,
        'intent': intent,
        'state_tags': state_tags,
    }
