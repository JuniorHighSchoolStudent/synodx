"""Pairing and blind-relay command handlers."""

import json
from pathlib import Path

from synodx.interfaces.cli.cli_voice_commands import execute_voice_subcommand, register_voice_subcommand
from synodx.policy.lifecycle.device_pairing_policy import DevicePairingError, complete_device_pairing, create_pairing_challenge, default_device_ledger_path, list_paired_devices, revoke_paired_device
from synodx.interfaces.remote.e2ee_blind_relay import BLIND_ENVELOPE_SCHEMA, RelayCapabilityError, generate_x25519_keypair, has_mobile_crypto, make_blind_relay_server
from synodx.interfaces.remote.mobile_quick_connect import build_quick_connect_bundle
from synodx.interfaces.remote.qr_matrix_svg import render_qr_ansi, render_qr_svg

MOBILE_COMMANDS = ('pair', 'relay', 'voice')


def _emit(value, output=None):
    text = json.dumps(value, ensure_ascii=False, indent=2)
    if output is None:
        print(text)
        return
    Path(output).write_text(text + '\n', encoding='utf-8')


def _fail(args, err):
    _emit({'ok': False, 'code': err.code, 'message': str(err)}, args.output)
    return 2


def _ledger(args):
    if args.ledger_path is not None:
        return args.ledger_path
    return default_device_ledger_path(args.project)


def _add_ledger(parser):
    parser.add_argument('--project', type=Path, default=Path('.'))
    parser.add_argument('--ledger-path', type=Path)
    parser.add_argument('--output', type=Path)


def _register_pair(commands):
    command = commands.add_parser('pair')
    actions = command.add_subparsers(dest='pair_action', required=True)
    challenge = actions.add_parser('challenge')
    _add_ledger(challenge)
    challenge.add_argument('--role', choices=('viewer', 'operator', 'owner'), default='owner')
    challenge.add_argument('--endpoint-url', default='http://127.0.0.1:8765')
    challenge.add_argument('--ttl', type=int, default=60)
    challenge.add_argument('--svg-out', type=Path)
    challenge.add_argument('--no-ansi', action='store_true')
    complete = actions.add_parser('complete')
    _add_ledger(complete)
    complete.add_argument('--challenge-id', required=True)
    complete.add_argument('--code', required=True)
    complete.add_argument('--label', default='mobile-pwa')
    complete.add_argument('--pubkey')
    devices = actions.add_parser('devices')
    _add_ledger(devices)
    revoke = actions.add_parser('revoke')
    _add_ledger(revoke)
    revoke.add_argument('--device-id', required=True)
    quick = actions.add_parser('quick-connect')
    _add_ledger(quick)
    quick.add_argument('--role', choices=('viewer', 'operator', 'owner'), default='owner')
    quick.add_argument('--endpoint-url', default=None)
    quick.add_argument('--port', type=int, default=8765)
    quick.add_argument('--scheme', choices=('http', 'https'), default='http')
    quick.add_argument('--ttl', type=int, default=60)
    quick.add_argument('--svg-out', type=Path)
    quick.add_argument('--no-ansi', action='store_true')


def _register_relay(commands):
    command = commands.add_parser('relay')
    actions = command.add_subparsers(dest='relay_action', required=True)
    for name in ('status', 'keygen'):
        actions.add_parser(name).add_argument('--output', type=Path)
    serve = actions.add_parser('serve-blind')
    serve.add_argument('--host', default='127.0.0.1')
    serve.add_argument('--port', type=int, default=8790)
    serve.add_argument('--max-queue', type=int, default=64)
    serve.add_argument('--once', action='store_true')
    serve.add_argument('--output', type=Path)


def register_mobile_subcommands(commands):
    _register_pair(commands)
    _register_relay(commands)
    register_voice_subcommand(commands)


def _pair_challenge(args):
    try:
        challenge = create_pairing_challenge(
            _ledger(args), role=args.role, endpoint_url=args.endpoint_url, ttl_sec=args.ttl,
        )
    except DevicePairingError as err:
        return _fail(args, err)
    if args.svg_out is not None:
        args.svg_out.write_text(render_qr_svg(challenge['qr_payload']), encoding='utf-8')
    if not args.no_ansi:
        challenge['qr_ansi'] = render_qr_ansi(challenge['qr_payload'])
    _emit(challenge, args.output)
    return 0


def _pair_complete(args):
    try:
        result = complete_device_pairing(
            _ledger(args), challenge_id=args.challenge_id, one_time_code=args.code,
            device_label=args.label, device_pubkey=args.pubkey,
        )
    except DevicePairingError as err:
        return _fail(args, err)
    _emit(result, args.output)
    return 0


def _pair_devices(args):
    _emit({'devices': list_paired_devices(_ledger(args))}, args.output)
    return 0


def _pair_revoke(args):
    try:
        result = revoke_paired_device(_ledger(args), args.device_id)
    except DevicePairingError as err:
        return _fail(args, err)
    _emit(result, args.output)
    return 0


def _relay_status(args):
    _emit({
        'ok': True, 'mobile_crypto_available': has_mobile_crypto(),
        'envelope_schema': BLIND_ENVELOPE_SCHEMA,
    }, args.output)
    return 0


def _relay_keygen(args):
    try:
        result = generate_x25519_keypair()
    except RelayCapabilityError as err:
        return _fail(args, err)
    _emit(result, args.output)
    return 0


def _relay_serve(args):
    server = make_blind_relay_server(
        args.host, args.port, max_queue_per_channel=args.max_queue,
    )
    try:
        if not args.once:
            server.serve_forever()
            return 0
        actual_port = server.server_address[1]
        _emit({
            'ok': True, 'relay_url': f'http://{args.host}:{actual_port}',
            'mode': 'zero_knowledge_blind_relay',
        }, args.output)
        return 0
    finally:
        server.server_close()


def _quick_connect_error(args, err):
    code = getattr(err, 'code', 'invalid_quick_connect')
    _emit({'ok': False, 'code': code, 'message': str(err)}, args.output)
    return 2


def _pair_quick_connect(args):
    try:
        bundle = build_quick_connect_bundle(
            _ledger(args), endpoint_url=args.endpoint_url, port=args.port,
            scheme=args.scheme, role=args.role, ttl_sec=args.ttl,
            include_ansi=not args.no_ansi, include_svg=True,
        )
    except (DevicePairingError, ValueError) as err:
        return _quick_connect_error(args, err)
    if args.svg_out is not None:
        args.svg_out.write_text(bundle['qr_svg'], encoding='utf-8')
    _emit(bundle, args.output)
    return 0


def execute_mobile_subcommand(args) -> int:
    if args.command == 'voice':
        return execute_voice_subcommand(args)
    if args.command == 'pair':
        handlers = {
            'challenge': _pair_challenge, 'complete': _pair_complete,
            'devices': _pair_devices, 'revoke': _pair_revoke,
            'quick-connect': _pair_quick_connect,
        }
        return handlers[args.pair_action](args)
    handlers = {
        'status': _relay_status, 'keygen': _relay_keygen, 'serve-blind': _relay_serve,
    }
    return handlers[args.relay_action](args)
