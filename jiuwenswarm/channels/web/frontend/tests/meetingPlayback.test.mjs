import assert from 'node:assert/strict';
import test from 'node:test';
import { setImmediate as tick } from 'node:timers/promises';
import { MeetingPlayback, meetingOwnsAudio } from '../src/features/teamMeeting/playback.ts';

async function setup(t) {
  const calls = [];
  const sources = [];
  const listeners = new Map();
  const errors = [];
  const transport = {
    async request(method, fields) {
      assert.equal(method, 'meeting.playback');
      calls.push(fields);
      if (fields.action === 'chunk') return { audio_base64: 'YXVkaW8=' };
      return {};
    },
    on(name, handler) {
      listeners.set(name, handler);
      return () => listeners.delete(name);
    },
    onStateChange(handler) {
      return this.on('state', handler);
    },
  };
  const previous = globalThis.AudioContext;
  globalThis.AudioContext = class {
    async resume() {}
    async close() {}
    async decodeAudioData(buffer) { return buffer; }
    createBufferSource() {
      const source = {
        start() { sources.push(this); },
        stop() { this.stopped = true; this.onended(); },
        connect() {},
        disconnect() {},
      };
      return source;
    }
  };
  const playback = new MeetingPlayback(transport, 's', () => {}, () => errors.push('closed'), () => errors.push('skip'));
  t.after(async () => {
    await playback.close();
    globalThis.AudioContext = previous;
  });
  await playback.start();
  async function send(fields) {
    listeners.get('meeting.playback')({
      payload: { ...calls[0], kind: 'speech', playback_id: 'p', chunk_count: 1, ...fields },
    });
    await tick();
  }
  return { playback, calls, errors, sources, send, listeners, transport };
}

test('each chunk must finish naturally, stale routes and duplicate grants are ignored', async (t) => {
  const { calls, sources, send, playback } = await setup(t);
  assert.ok(meetingOwnsAudio('s'));
  await send({ startup_id: 'old' });
  await send({ session_id: 'other' });
  await send({ chunk_count: 2 });
  await send({ chunk_count: 2 });
  assert.deepEqual(calls.map((c) => c.action), ['open', 'chunk']);
  sources[0].onended();
  await tick();
  assert.equal(calls.at(-1).index, 1);
  sources[1].onended();
  await tick();
  assert.equal(calls.at(-1).outcome, 'completed');
  assert.equal(calls.at(-1).count, 2);
  await playback.close();
  assert.equal(meetingOwnsAudio('s'), false);
});

test('interrupt stops the audio source before acknowledgment without reporting completion', async (t) => {
  const { calls, sources, send } = await setup(t);
  await send({});
  await send({ kind: 'interrupt', stop_id: 'stop' });
  assert.equal(sources[0].stopped, true);
  assert.deepEqual(calls.map((c) => c.action), ['open', 'chunk', 'stopped']);
  await send({ playback_id: 'next' });
  assert.equal(sources.length, 2);
});

test('provider failure skips a turn and disconnect retires the audio owner', async (t) => {
  const { transport, listeners, calls, send, errors } = await setup(t);
  const request = transport.request;
  transport.request = async (method, fields) => {
    if (fields.action === 'chunk') throw new Error('provider');
    return request(method, fields);
  };
  await send({});
  assert.equal(calls.at(-1).outcome, 'failed');
  assert.equal(calls.at(-1).count, 0);
  listeners.get('state')('offline');
  assert.equal(listeners.size, 0);
  assert.deepEqual(errors, ['skip', 'closed']);
  assert.equal(meetingOwnsAudio('s'), false);
});
