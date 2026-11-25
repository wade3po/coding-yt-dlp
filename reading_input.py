"""Parse structured reading scripts supplied as labelled text or JSON."""
import json
import re

_LABEL = re.compile(r'(?m)^[ \t]*【(出处|作者|分类|主题|正文)】[ \t]*')
_SEPARATOR = re.compile(r'(?m)^[ \t]*={3,}[ \t]*$')


def parse_reading_input(value):
    if isinstance(value, str):
        value = value.strip()
        if not value:
            raise ValueError('请填写文案')
        if value.startswith(('[', '{')):
            try:
                value = json.loads(value)
            except json.JSONDecodeError as exc:
                raise ValueError(f'JSON 格式不正确：第 {exc.lineno} 行第 {exc.colno} 列') from exc
        else:
            parsed = []
            for index, block in enumerate(_SEPARATOR.split(value), 1):
                block = block.strip()
                if not block:
                    raise ValueError(f'第 {index} 段为空，请检查 === 分隔线')
                matches = list(_LABEL.finditer(block))
                if not matches or block[:matches[0].start()].strip():
                    raise ValueError(f'第 {index} 段请使用【出处】【主题】【正文】标记')
                fields = {}
                for pos, match in enumerate(matches):
                    label = match.group(1)
                    if label in fields:
                        raise ValueError(f'第 {index} 段的【{label}】重复')
                    end = matches[pos + 1].start() if pos + 1 < len(matches) else len(block)
                    fields[label] = block[match.end():end].strip()
                source = fields.get('出处')
                if source and '【作者】' in source:
                    if '作者' in fields:
                        raise ValueError(f'第 {index} 段的【作者】重复')
                    source, fields['作者'] = (part.strip() for part in source.split('【作者】', 1))
                parsed.append({'source': source, 'author': fields.get('作者', ''), 'theme_hook': fields.get('主题'),
                               'content': fields.get('正文'), 'category': fields.get('分类', '')})
            value = parsed
    if not isinstance(value, list) or not value:
        raise ValueError('请提供至少一段文案或非空 JSON 数组')
    stories = []
    for index, entry in enumerate(value, 1):
        if not isinstance(entry, dict):
            raise ValueError(f'第 {index} 项必须是对象')
        source = entry.get('source')
        hook = entry.get('theme_hook', entry.get('them_hook'))
        content = entry.get('content')
        author = entry.get('author', '')
        if not isinstance(author, str):
            raise ValueError(f'第 {index} 段的作者必须是文字')
        if not all(isinstance(x, str) and x.strip() for x in (source, hook, content)):
            raise ValueError(f'第 {index} 段需要填写出处、主题和正文')
        stories.append({'source': source.strip(), 'author': author.strip(), 'hook': hook.strip(), 'content': content.strip()})
    return stories
