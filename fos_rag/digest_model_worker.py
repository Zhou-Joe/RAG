"""Bounded, tool-free HTTP transport for a prepared Digest chat completion."""
import json
import sys

import httpx


class InvalidReply(Exception):
    pass


def _text(part):
    if part.get('tool_calls') or part.get('function_call'):
        raise InvalidReply('tools')
    if part.get('refusal'):
        raise InvalidReply('refusal')
    content = part.get('content')
    if isinstance(content, list):
        if any(not isinstance(item, dict) or item.get('type') != 'text' for item in content):
            raise InvalidReply('format')
        content = '\n'.join(item.get('text', '') for item in content)
    if content is not None and not isinstance(content, str):
        raise InvalidReply('format')
    return content or ''


def _completion(raw):
    # Some compatible servers return a complete JSON response even for streaming requests.
    if raw.lstrip().startswith(b'{'):
        choice = json.loads(raw)['choices'][0]
        finish = choice.get('finish_reason')
        text = _text(choice['message'])
        if finish is None:
            finish = 'stop'
    else:
        pieces, finish = [], None
        for line in raw.splitlines():
            if not line.startswith(b'data:'):
                continue
            data = line[5:].strip()
            if data == b'[DONE]':
                break
            if not data:
                continue
            frame = json.loads(data)
            if frame.get('error'):
                raise InvalidReply('stream')
            if not frame.get('choices'):  # Usage-only frame.
                continue
            choice = frame['choices'][0]
            pieces.append(_text(choice.get('delta') or {}))
            if choice.get('finish_reason'):
                finish = choice['finish_reason']
                if finish != 'stop':
                    break
        text = ''.join(pieces)
    if finish == 'length':
        raise InvalidReply('length')
    if finish == 'content_filter':
        raise InvalidReply('refusal')
    if finish != 'stop':
        raise InvalidReply('stream')
    if not text.strip():
        raise InvalidReply('empty')
    return {'ok': True, 'content': text.strip(), 'finish_reason': finish}


def complete(value):
    config, payload = value['config'], value['payload']
    if any(key in payload for key in ('tools', 'tool_choice', 'functions', 'function_call')):
        return {'ok': False, 'error': 'tools'}
    headers = {'Authorization': 'Bearer ' + config['api_key']} if config.get('api_key') else {}
    extensions = {}
    if config.get('tls_name'):
        headers['Host'] = config['host_header']
        extensions['sni_hostname'] = config['tls_name']
    try:
        with httpx.Client(timeout=httpx.Timeout(config['timeout'], connect=5),
                          trust_env=False, follow_redirects=False) as client:
            with client.stream('POST', config['base_url'].rstrip('/') + '/chat/completions',
                               headers=headers, extensions=extensions, json=payload) as response:
                if response.status_code != 200:
                    return {'ok': False, 'error': 'http', 'status': response.status_code}
                raw = bytearray()
                for chunk in response.iter_bytes():
                    # SSE includes a JSON envelope for every token, including reasoning and usage.
                    if len(raw) + len(chunk) > 16 * 1024 * 1024:
                        raise InvalidReply('size')
                    raw.extend(chunk)
        return _completion(raw)
    except InvalidReply as exc:
        return {'ok': False, 'error': str(exc)}
    except httpx.TimeoutException:
        return {'ok': False, 'error': 'timeout'}
    except httpx.HTTPError:
        return {'ok': False, 'error': 'connection'}
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return {'ok': False, 'error': 'format'}


if __name__ == '__main__':
    try:
        result = complete(json.loads(sys.stdin.read(192 * 1024)))
    except Exception:
        result = {'ok': False, 'error': 'worker'}
    print(json.dumps(result, ensure_ascii=False))
