/** How planned and applied changes are shown, in bulk settings and in a replacement. */
import type { ConfigChange, ConfigJob, ConfigJobDevice, ConfigValue } from '../api';
import { api } from '../api';

const POLL_MS = 600;

export const OPTION_LABELS: Record<string, string> = {
  off: 'Off',
  on: 'On',
  restore_last: 'Restore last state',
  follow_input: 'Follow the input',
};

export const RESULT_LABELS: Record<ConfigChange['result'], string> = {
  pending: 'waiting',
  verified: 'done',
  sent: 'sent, cannot be checked',
  failed: 'failed',
  not_written: 'not written',
  unknown: 'unknown',
};

export const STATE_LABELS: Record<ConfigJobDevice['state'], string> = {
  pending: 'waiting',
  running: 'working…',
  ok: 'done',
  partial: 'partly done',
  failed: 'failed',
  skipped: 'nothing to do',
};

export const STATE_TAGS: Record<ConfigJobDevice['state'], string> = {
  pending: 'disabled',
  running: 'running',
  ok: 'ok',
  partial: 'partial',
  failed: 'failed',
  skipped: 'disabled',
};

export function show(change: ConfigChange, value: ConfigValue): string {
  if (change.key === 'auto_on' || change.key === 'auto_off') return value ? `${value} s` : 'off';
  if (value === null || value === '') return '(none)';
  if (typeof value === 'boolean') return value ? 'yes' : 'no';
  return OPTION_LABELS[String(value)] ?? String(value);
}

export const nameOf = (device: { name: string | null; device_id?: string; id?: string }) =>
  device.name || device.device_id || device.id || '';

/** Report a job's state until it is done. */
export async function followJob(jobId: string, onState: (job: ConfigJob) => void): Promise<void> {
  for (;;) {
    const state = await api.configJob(jobId);
    onState(state);
    if (state.status === 'done') return;
    await new Promise((resolve) => setTimeout(resolve, POLL_MS));
  }
}
