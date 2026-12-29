"""Voice intake CLI: capabilities, blurt intake, listing, and local transcription."""

import json
from pathlib import Path

from synodx.orchestration.scheduler.owner_intent_gateway import submit_owner_help_request
from synodx.orchestration.scheduler.voice_input_intake import ALLOWED_VOICE_SOURCES as _SOURCES, VoiceCapabilityError, detect_local_stt_backends, list_voice_blurt_intakes, save_voice_blurt_intake, transcribe_local_audio_bytes

# Voice intake sources imported from voice_input_intake.ALLOWED_VOICE_SOURCES.


def _emit(value, output=None):
    text = json.dumps(value, ensure_ascii=False, indent=2)
    if output is None:
        print(text)
        return
    Path(output).write_text(text + '\n', encoding='utf-8')


def _fail(args, err):
    _emit({'ok': False, 'code': err.code, 'message': str(err)}, getattr(args, 'output', None))
    return 2


def _add_output(parser):
    parser.add_argument('--output', type=Path)


def _register_intake(actions):
    intake = actions.add_parser('intake')
    intake.add_argument('--text', required=True)
    intake.add_argument('--project', type=Path, default=Path('.'))
    intake.add_argument('--source', choices=_SOURCES, default='keyboard_dictation')
    intake.add_argument('--locale', default='zh-CN')
    intake.add_argument('--context-ref', action='append', dest='context_refs')
    intake.add_argument('--submit-help', action='store_true')
    _add_output(intake)


def register_voice_subcommand(commands):
    command = commands.add_parser('voice')
    actions = command.add_subparsers(dest='voice_action', required=True)
    _add_output(actions.add_parser('capabilities'))
    _register_intake(actions)
    listing = actions.add_parser('list')
    listing.add_argument('--project', type=Path, default=Path('.'))
    listing.add_argument('--limit', type=int, default=20)
    _add_output(listing)
    transcribe = actions.add_parser('transcribe')
    transcribe.add_argument('--audio-file', type=Path, required=True)
    transcribe.add_argument('--locale', default='zh-CN')
    _add_output(transcribe)


def _with_help(args, record):
    item = submit_owner_help_request(
        args.project, work_ref='voice-blurt', role_id='local-loopback',
        title='Voice blurt', question=record['cleaned_text'],
        context_refs=record.get('context_refs') or (),
    )
    emitted = dict(record)
    emitted['help_request'] = item
    return emitted


def _voice_capabilities(args):
    _emit(detect_local_stt_backends(), args.output)
    return 0


def _voice_intake(args):
    try:
        record = save_voice_blurt_intake(
            args.project, raw_transcript=args.text, source=args.source,
            locale=args.locale, context_refs=args.context_refs or (),
        )
        if args.submit_help:
            record = _with_help(args, record)
    except VoiceCapabilityError as err:
        return _fail(args, err)
    _emit(record, args.output)
    return 0


def _voice_list(args):
    try:
        rows = list_voice_blurt_intakes(args.project, limit=args.limit)
    except VoiceCapabilityError as err:
        return _fail(args, err)
    _emit({'intakes': rows}, args.output)
    return 0


def _voice_transcribe(args):
    try:
        audio = Path(args.audio_file)
        result = transcribe_local_audio_bytes(
            audio.read_bytes(), filename=audio.name, locale=args.locale,
        )
    except VoiceCapabilityError as err:
        return _fail(args, err)
    _emit(result, args.output)
    return 0


def execute_voice_subcommand(args) -> int:
    handlers = {
        'capabilities': _voice_capabilities, 'intake': _voice_intake,
        'list': _voice_list, 'transcribe': _voice_transcribe,
    }
    return handlers[args.voice_action](args)
