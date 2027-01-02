#!/usr/bin/env python3
"""Verify MarbleAudio logs microphone publish counters only after input::publish()."""
from pathlib import Path

source = (Path(__file__).resolve().parents[2] / 'package/MarbleAudio.cpp').read_text()


def mask(text):
    """Blank comments and string/char literals while preserving offsets."""
    out = list(text)
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == '/' and i + 1 < n and text[i + 1] == '/':
            while i < n and text[i] != '\n':
                out[i] = ' '
                i += 1
        elif c == '/' and i + 1 < n and text[i + 1] == '*':
            out[i] = out[i + 1] = ' '
            i += 2
            while i + 1 < n and not (text[i] == '*' and text[i + 1] == '/'):
                if text[i] != '\n':
                    out[i] = ' '
                i += 1
            if i + 1 < n:
                out[i] = out[i + 1] = ' '
                i += 2
        elif c in '"\'':
            quote = c
            out[i] = ' '
            i += 1
            while i < n and text[i] != quote:
                if text[i] == '\\' and i + 1 < n:
                    out[i] = ' '
                    i += 1
                if i < n and text[i] != '\n':
                    out[i] = ' '
                i += 1
            if i < n:
                out[i] = ' '
                i += 1
        else:
            i += 1
    return ''.join(out)


def matching_brace(text, start):
    assert text[start] == '{', text[start:start + 40]
    depth = 0
    for i in range(start, len(text)):
        if text[i] == '{':
            depth += 1
        elif text[i] == '}':
            depth -= 1
            if depth == 0:
                return i
    raise AssertionError('unbalanced braces')


def function_body(text, signature):
    start = text.index(signature)
    brace = text.index('{', start)
    return text[brace:matching_brace(text, brace) + 1]


masked = mask(source)
worker = function_body(masked, 'void worker(void *, wait_result_t)')

publish = worker.index('input::publish()')
log = worker.index('logProbeCounters()')
assert publish < log, 'logProbeCounters() must run after input::publish()'
assert worker.count('logProbeCounters()') == 1, 'input-counter log should only run in the graphsReady path'

graphs = worker.index('if (graphsReady)')
block = worker[graphs:graphs + len(worker)]
open_brace = block.index('{')
close = matching_brace(worker, graphs + open_brace)
graphs_body = worker[graphs + open_brace:close + 1]
assert 'input::publish()' in graphs_body, 'graphsReady path must publish input'
assert 'logProbeCounters()' in graphs_body, 'graphsReady path must log input counters'
assert graphs_body.index('input::publish()') < graphs_body.index('logProbeCounters()'), \
    'input-counter log must follow input::publish() inside graphsReady'

voice_log = function_body(masked, 'static void logVoiceProbe()')
counters_log = function_body(masked, 'static void logProbeCounters()')
assert 'native_xigua_input' not in voice_log, 'pre-publish voice log must not read input publish counters'
assert 'native_xigua_input_mics' not in voice_log
assert 'native_xigua_input[0]' in counters_log and 'native_xigua_input_mics[0]' in counters_log
assert 'logVoiceProbe()' in worker, 'worker must keep a voice log when graphsReady is false'

print('PASS: MarbleAudio input publish counters are logged after input::publish() in the graphsReady path')
