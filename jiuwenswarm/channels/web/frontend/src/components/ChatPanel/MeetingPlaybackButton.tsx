import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Loader2, Volume2, VolumeX } from 'lucide-react';

import { MeetingPlayback } from '../../features/teamMeeting/playback';
import { webClient } from '../../services/webClient';
import { stopAllTts } from '../../utils/tts';
import { toast } from '../ui/Toast/toastStore';

export function MeetingPlaybackButton({ sessionId }: { sessionId: string }) {
  const { t } = useTranslation();
  const [enabled, setEnabled] = useState(false);
  const [busy, setBusy] = useState(false);
  const [active, setActive] = useState(false);
  const [speaking, setSpeaking] = useState<{ speaker: string; voice: string }>();
  const current = useRef<MeetingPlayback | null>(null);

  useEffect(() => {
    let disposed = false;
    void webClient.request<{ team_meeting_enabled?: string }>('config.get').then((config) => {
      if (!disposed) setEnabled(config.team_meeting_enabled === 'true');
    }).catch(() => {});
    return () => {
      disposed = true;
      void current.current?.close().catch(() => {});
      current.current = null;
    };
  }, [sessionId]);

  if (!enabled) return null;

  const reset = () => {
    current.current = null;
    setSpeaking(undefined);
    setActive(false);
    setBusy(false);
  };
  const fail = () => {
    reset();
    toast.open({ content: t('meetingPlayback.failed'), variant: 'error' });
  };
  const toggle = async () => {
    if (busy) return;
    setBusy(true);
    try {
      if (current.current) {
        await current.current.close();
        reset();
        return;
      }
      stopAllTts();
      const playback = new MeetingPlayback(
        webClient,
        sessionId,
        (speaker, voice) => setSpeaking(speaker && voice ? { speaker, voice } : undefined),
        fail,
        () => toast.open({ content: t('meetingPlayback.skipped'), variant: 'warning' }),
      );
      current.current = playback;
      await playback.start();
      if (current.current === playback) {
        setActive(true);
        setBusy(false);
      }
    } catch {
      void current.current?.close().catch(() => {});
      fail();
    }
  };

  const label = speaking
    ? t('meetingPlayback.speaker', speaking)
    : active ? t('meetingPlayback.stop') : busy ? t('meetingPlayback.starting') : t('meetingPlayback.start');
  const Icon = busy ? Loader2 : active ? VolumeX : Volume2;
  return (
    <button
      type="button"
      className={active ? 'chat-input-btn chat-input-btn--stop' : 'chat-input-btn'}
      aria-label={label}
      title={label}
      aria-pressed={active}
      disabled={busy}
      data-testid="chat-panel-input-meeting-playback"
      onClick={() => void toggle()}
    >
      <Icon className={busy ? 'chat-input-btn-icon chat-input-btn-icon--spin' : 'chat-input-btn-icon'} aria-hidden />
    </button>
  );
}
