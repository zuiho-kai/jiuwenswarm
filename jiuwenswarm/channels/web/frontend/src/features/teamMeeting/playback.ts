type Fields = Record<string, unknown>;
type Event = {
  session_id: string;
  startup_id: string;
  kind: 'speech' | 'interrupt' | 'shutdown' | 'closed' | 'error';
  playback_id: string;
  stop_id: string;
  speaker: string;
  voice: string;
  chunk_count: number;
};
type Transport = {
  request<T>(method: string, params: Fields, options: { timeoutMs: number }): Promise<T>;
  on<T>(name: string, handler: (event: { payload: T }) => void): () => void;
  onStateChange(handler: (state: string) => void): () => void;
};

const owners = new Map<string, MeetingPlayback>();
export const meetingOwnsAudio = (id: string) => owners.has(id);

export class MeetingPlayback {
  private readonly id = crypto.getRandomValues(new Uint32Array(4)).join('-');
  private readonly transport: Transport;
  private readonly session: string;
  private readonly update: (speaker?: string, voice?: string) => void;
  private readonly failed: () => void;
  private readonly skipped: () => void;
  private readonly audio = new AudioContext();
  private readonly subscriptions: Array<() => void> = [];
  private source?: AudioBufferSourceNode;
  private current?: string;
  private closed = false;
  private opened = false;

  constructor(
    transport: Transport,
    session: string,
    update: (speaker?: string, voice?: string) => void,
    failed: () => void,
    skipped: () => void,
  ) {
    this.transport = transport;
    this.session = session;
    this.update = update;
    this.failed = failed;
    this.skipped = skipped;
  }

  private request<T>(action: string, fields: Fields = {}) {
    return this.transport.request<T>(
      'meeting.playback',
      { session_id: this.session, startup_id: this.id, action, ...fields },
      { timeoutMs: action === 'chunk' ? 60000 : 20000 },
    );
  }

  async start() {
    if (this.closed || owners.has(this.session)) throw new Error('busy');
    owners.set(this.session, this);
    this.subscriptions.push(
      this.transport.on<Event>('meeting.playback', ({ payload }) => {
        if (payload.session_id !== this.session || payload.startup_id !== this.id || this.closed) return;
        void this.handle(payload).catch(() => this.fail());
      }),
      this.transport.onStateChange((state) => {
        if (state !== 'ready') this.fail();
      }),
    );
    // Resume inside the button gesture, before awaiting any network operation.
    await this.audio.resume();
    if (this.closed) return;
    this.opened = true;
    await this.request('open');
    if (!this.closed && !this.current) this.update();
  }

  private async handle(event: Event) {
    if (event.kind === 'interrupt' || event.kind === 'shutdown') {
      if (this.current && event.playback_id !== this.current) return;
      this.stopAudio();
      this.update();
      await this.request('stopped', { stop_id: event.stop_id });
      if (event.kind === 'shutdown') this.fail();
      return;
    }
    if (event.kind !== 'speech') return this.fail();
    if (this.current === event.playback_id) return;
    if (this.current || !event.playback_id || !Number.isInteger(event.chunk_count) || event.chunk_count < 1) {
      return this.fail();
    }
    const playback_id = event.playback_id;
    this.current = playback_id;
    this.update(event.speaker, event.voice);
    let count = 0;
    let outcome = 'completed';
    try {
      for (; count < event.chunk_count; count++) {
        const chunk = await this.request<{ audio_base64: string }>('chunk', { playback_id, index: count });
        if (this.current !== playback_id) return;
        const bytes = Uint8Array.from(atob(chunk.audio_base64), (char) => char.charCodeAt(0));
        const buffer = await this.audio.decodeAudioData(bytes.buffer);
        if (this.current !== playback_id) return;
        const source = this.audio.createBufferSource();
        this.source = source;
        source.buffer = buffer;
        source.connect(this.audio.destination);
        await new Promise<void>((resolve) => {
          source.onended = () => resolve();
          source.start();
        });
        if (this.current !== playback_id) return;
        source.disconnect();
        this.source = undefined;
      }
    } catch {
      if (this.current !== playback_id) return;
      outcome = 'failed';
      this.skipped();
    }
    // The next grant may be delivered before the receipt response arrives.
    this.stopAudio();
    this.update();
    await this.request('result', { playback_id, count, outcome });
  }

  private stopAudio() {
    this.current = undefined;
    const source = this.source;
    this.source = undefined;
    if (source) {
      if (source.buffer) source.stop();
      source.disconnect();
    }
  }

  private fail() {
    if (this.closed) return;
    this.failed();
    void this.close().catch(() => {});
  }

  async close() {
    if (this.closed) return;
    this.closed = true;
    this.stopAudio();
    this.subscriptions.forEach((unsubscribe) => unsubscribe());
    if (owners.get(this.session) === this) owners.delete(this.session);
    void this.audio.close();
    if (this.opened) await this.request('close');
  }
}
