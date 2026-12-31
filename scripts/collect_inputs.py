#!/usr/bin/env python3
"""Write the local board.json and identity.adt inputs.

board.json attests the tracked profiles/storage.json (the installed Data volume record);
identity.adt is written from a hex unique-chip-id read from stdin, the value the bootloader
also reports as its serial. The identity value is never echoed.
"""
import argparse
import hashlib
import json
import os
import sys
import uuid
from pathlib import Path

from adt import write_adt
from marble_workspace import DEVICE, ROOT


def board_record(profile):
    try:
        raw = Path(profile).read_bytes()
        spec = json.loads(raw)
        uuid.UUID(spec['data_volume_uuid'])
        logical = spec['data_logical_bytes']
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise ValueError(f'{profile}: invalid storage profile: {error}') from error
    if not isinstance(logical, int) or isinstance(logical, bool) or logical <= 0 or logical % 4096:
        raise ValueError('data_logical_bytes must be a positive 4096-byte multiple')
    return {'storage_profile_sha256': hashlib.sha256(raw).hexdigest(),
            'data_logical_bytes': logical,
            'data_uuid': spec['data_volume_uuid']}


def parse_seed(text):
    value = text.strip().lower()
    if value.startswith('0x'):
        value = value[2:]
    if not value or any(character not in '0123456789abcdef' for character in value):
        raise ValueError('unique-chip-id must be hexadecimal')
    seed = int(value, 16)
    if not 0 < seed < 1 << 64:
        raise ValueError('unique-chip-id must fit 8 bytes and be nonzero')
    return seed


def identity_tree(seed):
    if not 0 < seed < 1 << 64:
        raise ValueError('unique-chip-id must fit 8 bytes and be nonzero')
    return ({}, [({'name': b'chosen\0', 'unique-chip-id': seed.to_bytes(8, 'little')}, [])])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--output-dir', type=Path, default=None)
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('board', help='derive board.json from profiles/storage.json')
    actions.add_parser('identity', help='write identity.adt from a hex unique-chip-id on stdin')
    args = parser.parse_args(argv)
    directory = args.output_dir or (ROOT / 'inputs')
    directory.mkdir(parents=True, exist_ok=True)
    if args.action == 'board':
        record = board_record(DEVICE / 'profiles/storage.json')
        path = directory / 'board.json'
        path.write_text(json.dumps(record, indent=2) + '\n')
    else:
        path = directory / 'identity.adt'
        try:
            seed = parse_seed(sys.stdin.read())
        except ValueError as error:
            parser.error(str(error))
        data = write_adt(identity_tree(seed))
        with open(path, 'wb', opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
    print(path)


if __name__ == '__main__':
    main()
