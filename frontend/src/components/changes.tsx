/** How planned and applied changes are shown, in bulk settings, replacements and repairs. */
import type {
  ConfigChange,
  ConfigDevicePlan,
  ConfigJob,
  ConfigJobDevice,
  ConfigSkipped,
  ConfigValue,
} from '../api';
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

const labelOf = (item: { label: string; channel_label: string | null }) =>
  [item.channel_label, item.label].filter(Boolean).join(' · ');

function Skipped({ items, title }: { items: ConfigSkipped[]; title: string }) {
  if (!items.length) return null;
  return (
    <>
      <p className="small replace-title">{title}</p>
      <ul className="muted">
        {items.map((item) => (
          <li key={item.key}>
            {labelOf(item)}: {item.reason}
          </li>
        ))}
      </ul>
    </>
  );
}

/** One device of a preview: what changes, what does not, and why. */
export function PlannedDevice({
  device,
  role,
  leftOut = 'Not copied',
}: {
  device: ConfigDevicePlan;
  role?: string;
  leftOut?: string;
}) {
  return (
    <div className="bulk-device">
      <div className="slot-head">
        <strong>{nameOf(device)}</strong>
        <span className="muted small">{[role, device.ip].filter(Boolean).join(' · ')}</span>
      </div>
      {device.error && <p className="error">{device.error}</p>}
      {device.warnings.map((warning) => (
        <div className="notice" key={warning}>{warning}</div>
      ))}
      {device.changes.length > 0 && (
        <table>
          <tbody>
            {device.changes.map((change) => (
              <tr key={change.key}>
                <td>{labelOf(change)}</td>
                <td>
                  {change.secret ? 'copied, not shown' : (
                    <>
                      <span className="bulk-from">{show(change, change.from)}</span> →{' '}
                      <strong>{show(change, change.to)}</strong>
                    </>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {!device.error && !device.changes.length && <p className="muted small">Nothing to change.</p>}
      <Skipped items={device.skipped} title={leftOut} />
    </div>
  );
}

/** One device of a job, with the result of each change. */
export function AppliedDevice({
  device,
  running,
  leftOut = 'Not copied',
}: {
  device: ConfigJobDevice;
  running: boolean;
  leftOut?: string;
}) {
  return (
    <div className="bulk-device">
      <div className="slot-head">
        <strong>{nameOf(device)}</strong>
        <span className={`tag tag-${STATE_TAGS[device.state]}`}>{STATE_LABELS[device.state]}</span>
      </div>
      {device.error && <p className="error">{device.error}</p>}
      {device.changes.length > 0 && (
        <table>
          <tbody>
            {device.changes.map((change) => (
              <tr key={change.key}>
                <td>{labelOf(change)}</td>
                <td>{change.secret ? 'copied, not shown' : show(change, change.to)}</td>
                <td>
                  {RESULT_LABELS[change.result]}
                  {change.detail && change.result !== 'sent' && change.detail !== device.error
                    ? `: ${change.detail}`
                    : ''}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {device.restarted && <p className="muted small">Restarted.</p>}
      {device.restart_required && !running && (
        <p className="notice">Restart it for all its settings to take effect.</p>
      )}
      <Skipped items={device.skipped} title={leftOut} />
    </div>
  );
}

export function Todo({ items }: { items: string[] }) {
  if (!items.length) return null;
  return (
    <div className="bulk-group">
      <h3>Left for you to do</h3>
      <ul className="replace-list">
        {items.map((item) => <li key={item}>{item}</li>)}
      </ul>
    </div>
  );
}
