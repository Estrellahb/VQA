"""One real request through the configured route or .env.local SOLVER_*; credentials stay in memory."""
import argparse, base64, getpass, json, os, sys, time
from datetime import datetime, timezone
from pathlib import Path
sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1] / 'api')]
from eval_runner_v3 import extract_video_frames
from gemini import Client
from routes import RoutedClient, resolve_solver_setup, validate_routes


def main():
    root = Path(__file__).resolve().parents[1]
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--routes', type=Path, help='Optional routes.json; defaults to env SOLVER_* / config/routes.json')
    p.add_argument('--env-file', type=Path, default=root / '.env.local', help='Optional env file (default: .env.local)')
    p.add_argument('--model', help='Target model ID (defaults to first resolved SOLVER model or gemini-4-neon)')
    p.add_argument('--video', type=Path)
    p.add_argument('--gemini-fps', type=float, default=0.25, help='Gemini inline videoMetadata.fps (default: 0.25)')
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--prompt-key', action='store_true')
    a = p.parse_args()

    env_file = a.env_file if (a.env_file and a.env_file.is_file()) else None
    if a.routes:
        routes_map = validate_routes(json.loads(a.routes.read_text(encoding='utf-8')))
        model = a.model or ('gemini-4-neon' if 'gemini-4-neon' in routes_map else next(iter(routes_map)))
    else:
        default_routes = json.loads((root / 'config/routes.json').read_text(encoding='utf-8')) if (root / 'config/routes.json').is_file() else {}
        default_settings = json.loads((root / 'config/settings.json').read_text(encoding='utf-8')) if (root / 'config/settings.json').is_file() else {}
        setup = resolve_solver_setup(default_routes, default_settings, env_file=env_file)
        routes_map = validate_routes(setup['routes'])
        model = a.model or (setup['models'][0] if setup['models'] else 'gemini-4-neon')

    route = routes_map[model]
    if a.prompt_key:
        os.environ[route['key_env']] = getpass.getpass(route['key_env'] + ' (hidden): ')
    if a.output.exists():
        raise ValueError('Use new probe output')
    client = RoutedClient(Client('unused'), {model: route}, env_file=env_file)
    a.output.mkdir(parents=True)

    prompt_text = 'In one short sentence, describe what visibly happens in this clip.' if a.video else '请只回复 OK'
    protocol = route.get('protocol', 'gemini_native')
    video_mode = route.get('video_mode') or ('image_frames' if protocol == 'anthropic_messages' else ('video_url' if protocol == 'openai_chat' else 'gemini_inline'))

    if protocol == 'anthropic_messages':
        endpoint = '/v1/messages'
        if a.video:
            frames = extract_video_frames(
                a.video,
                max_frames=int(route.get('max_frames', 500)),
                width=int(route.get('frame_width', 768)),
                quality=int(route.get('frame_quality', 5)),
                frame_fps=float(route.get('frame_fps', 1.0)),
            )
            content = []
            archived_content = []
            for label, b64 in frames:
                content.append({'type': 'text', 'text': label})
                content.append({'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/jpeg', 'data': b64}})
                archived_content.append({'type': 'text', 'text': label})
                archived_content.append({'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/jpeg', 'data': '[IMAGE_BASE64_OMITTED]'}})
            content.append({'type': 'text', 'text': prompt_text})
            archived_content.append({'type': 'text', 'text': prompt_text})
        else:
            content = prompt_text
            archived_content = prompt_text
        body = {'model': model, 'messages': [{'role': 'user', 'content': content}], 'max_tokens': 4096}
        archived = {'model': model, 'messages': [{'role': 'user', 'content': archived_content}], 'max_tokens': 4096}
    elif protocol == 'openai_chat':
        endpoint = '/v1/chat/completions'
        if a.video and video_mode == 'image_frames':
            frames = extract_video_frames(
                a.video,
                max_frames=int(route.get('max_frames', 500)),
                width=int(route.get('frame_width', 768)),
                quality=int(route.get('frame_quality', 5)),
                frame_fps=float(route.get('frame_fps', 1.0)),
            )
            content = []
            archived_content = []
            for label, b64 in frames:
                content.append({'type': 'text', 'text': label})
                content.append({'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,' + b64}})
                archived_content.append({'type': 'text', 'text': label})
                archived_content.append({'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,[IMAGE_BASE64_OMITTED]'}})
            content.append({'type': 'text', 'text': prompt_text})
            archived_content.append({'type': 'text', 'text': prompt_text})
        elif a.video:
            b64 = base64.b64encode(a.video.read_bytes()).decode()
            content = [
                {'type': 'video_url', 'video_url': {'url': 'data:video/mp4;base64,' + b64}},
                {'type': 'text', 'text': prompt_text},
            ]
            archived_content = [
                {'type': 'video_url', 'video_url': {'url': 'data:video/mp4;base64,[VIDEO_BASE64_OMITTED]'}},
                {'type': 'text', 'text': prompt_text},
            ]
        else:
            content = prompt_text
            archived_content = prompt_text
        body = {'model': model, 'messages': [{'role': 'user', 'content': content}], 'max_tokens': 4096}
        archived = {'model': model, 'messages': [{'role': 'user', 'content': archived_content}], 'max_tokens': 4096}
    else:
        endpoint = '/v1beta/models/' + model + ':generateContent'
        parts = []
        if a.video:
            parts.append({'inlineData': {'mimeType': 'video/mp4', 'data': base64.b64encode(a.video.read_bytes()).decode()}, 'videoMetadata': {'fps': float(a.gemini_fps)}})
        parts.append({'text': prompt_text})
        body = {'contents': [{'role': 'user', 'parts': parts}]}
        archived = json.loads(json.dumps(body))
        if a.video:
            archived['contents'][0]['parts'][0]['inlineData']['data'] = '[VIDEO_BASE64_OMITTED]'

    sent_at = datetime.now(timezone.utc).isoformat()
    resolved_base = client.routes[model]['base_url'].rstrip('/').removesuffix('/v1beta').removesuffix('/v1')
    (a.output / 'request.json').write_text(
        json.dumps({'model': model, 'protocol': protocol, 'video_mode': video_mode, 'url': resolved_base + endpoint, 'sent_at': sent_at, 'body': archived}, ensure_ascii=False, indent=2),
        encoding='utf-8',
    )
    started = time.time()
    try:
        raw, headers = client.request(endpoint, body)
        (a.output / 'response.json').write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding='utf-8')
        if protocol == 'anthropic_messages':
            answer = ''.join(part.get('text', '') for part in raw.get('content', []) if isinstance(part, dict) and part.get('type') == 'text')
            returned_model = raw.get('model')
        elif protocol == 'openai_chat':
            answer = str((raw.get('choices') or [{}])[0].get('message', {}).get('content', ''))
            returned_model = raw.get('model')
        else:
            answer = ''.join(part.get('text', '') for c in raw.get('candidates', []) for part in c.get('content', {}).get('parts', []) if not part.get('thought'))
            returned_model = raw.get('modelVersion')
        result = {
            'status': 'ok' if answer.strip() and (a.video or answer.strip() == 'OK') else 'unexpected_response',
            'requested_model': model,
            'returned_model': returned_model,
            'protocol': protocol,
            'video_mode': video_mode if a.video else None,
            'video_input': bool(a.video),
            'answer': answer[:800],
            'request_id': next((v for k, v in headers.items() if k.lower() == 'x-request-id'), None),
        }
    except Exception as e:
        result = {
            'status': 'error',
            'requested_model': model,
            'protocol': protocol,
            'video_input': bool(a.video),
            'error': str(e) if str(e).startswith('Gemini HTTP') else type(e).__name__,
            **getattr(e, 'transport_details', {}),
        }
    result['sent_at'] = sent_at
    result['elapsed_sec'] = round(time.time() - started, 2)
    (a.output / 'summary.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
