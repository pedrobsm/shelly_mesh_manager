/** Give a device one of its own saved configurations back (SPEC §9.5): choose → preview → result. */
import { useCallback, useEffect, useState } from 'react';
import type { ConfigJob, ConfigPlan, Device, SnapshotInfo } from '../api';
import { api } from '../api';
import { AppliedDevice, PlannedDevice, Todo, followJob, nameOf } from './changes';

type Props = {
  open: boolean;
  device: Device | undefined;
  demo: boolean;
  onClose: () => void;
  onApplied: () => void;
};

type Step = 'choose' | 'preview' | 'result';

const STEPS: [Step, string][] = [
  ['choose', '1. Configuration'],
  ['preview', '2. Preview'],
  ['result', '3. Result'],
];

export default function RestoreDevice({ open, device, demo, onClose, onApplied }: Props) {
  const [step, setStep] = useState<Step>('choose');
  const [snapshots, setSnapshots] = useState<SnapshotInfo[]>([]);
  const [snapshotId, setSnapshotId] = useState('');
  const [mqttPass, setMqttPass] = useState('');
  const [accept, setAccept] = useState<string[]>([]);
  const [plan, setPlan] = useState<ConfigPlan | null>(null);
  const [restart, setRestart] = useState(false);
  const [job, setJob] = useState<ConfigJob | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const running = busy && step === 'result';
  const deviceId = device?.id;

  const run = useCallback(async (work: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await work();
    } catch (exc) {
      setError((exc as Error).message);
    } finally {
      setBusy(false);
    }
  }, []);

  const startOver = useCallback(() => {
    setStep('choose');
    setSnapshotId('');
    setMqttPass('');
    setAccept([]);
    setPlan(null);
    setJob(null);
    if (deviceId) void run(async () => setSnapshots(await api.snapshots(deviceId)));
  }, [deviceId, run]);

  useEffect(() => {
    if (open && !running) startOver();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, startOver]);

  const preview = (leaveOut: string[]) =>
    run(async () => {
      if (!deviceId) return;
      setAccept(leaveOut);
      const next = await api.restorePlan({
        device_id: deviceId,
        snapshot_id: snapshotId,
        accept: leaveOut,
        ...(mqttPass ? { mqtt_pass: mqttPass } : {}),
      });
      setPlan(next);
      setRestart(false);
      setStep('preview');
    });

  const apply = () =>
    run(async () => {
      if (!plan) return;
      const { job_id: jobId } = await api.configApply(plan.plan_id, restart);
      setJob(null);
      setStep('result');
      await followJob(jobId, setJob);
      onApplied();
    });

  const changeCount = plan?.devices[0]?.changes.length ?? 0;
  const restartable = plan?.devices.some((item) => item.needs_restart) ?? false;
  const result = job?.status === 'done' ? job.replacement : null;
  const refused = (job?.devices[0]?.changes ?? [])
    .filter((change) => change.result === 'failed' && change.key !== 'mode')
    .map((change) => change.key);

  return (
    <section className="bulk" hidden={!open} aria-label="Restore device">
      <div className="panel-head">
        <h2>
          Restore {device && nameOf(device)}{' '}
          {demo && <span className="pill pill-demo">demo — nothing is sent</span>}
        </h2>
        <button className="button ghost" onClick={onClose} aria-label="Close">✕</button>
      </div>
      <ol className="bulk-steps">
        {STEPS.map(([key, label]) => (
          <li key={key} className={key === step ? 'current' : ''}>{label}</li>
        ))}
      </ol>

      <div className="bulk-body">
        {step === 'choose' && (
          <>
            <div className="bulk-group">
              <h3>Which saved configuration?</h3>
              <table>
                <thead>
                  <tr>
                    <th aria-label="Choose" />
                    <th>Saved</th>
                    <th>What the next one changed</th>
                  </tr>
                </thead>
                <tbody>
                  {snapshots.map((snapshot, index) => (
                    <tr key={snapshot.id}>
                      <td>
                        <input
                          type="radio"
                          name="restore-snapshot"
                          aria-label={new Date(snapshot.taken_at).toLocaleString()}
                          checked={snapshotId === snapshot.id}
                          onChange={() => setSnapshotId(snapshot.id)}
                        />
                      </td>
                      <td>
                        {new Date(snapshot.taken_at).toLocaleString()}
                        {snapshot.mode && <div className="muted small">{snapshot.mode} mode</div>}
                      </td>
                      <td className={index ? '' : 'muted'}>
                        {index
                          ? snapshot.summary.join(', ') || 'nothing that can be restored'
                          : 'the latest: how the device was at the last scan that found a change'}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <div className="bulk-group">
              <h3>MQTT</h3>
              <div className="bulk-setting">
                <span>Password (optional)</span>
                <input
                  type="password"
                  aria-label="MQTT password"
                  autoComplete="new-password"
                  value={mqttPass}
                  onChange={(event) => setMqttPass(event.target.value)}
                />
                <span className="muted small">
                  Only after a factory reset, and only if it uses MQTT with a user.
                </span>
              </div>
            </div>
          </>
        )}

        {step === 'preview' && plan && (
          <>
            <p className="muted small">Nothing has been written yet. The address of the device stays as it is.</p>
            {plan.devices.map((item) => (
              <PlannedDevice key={item.device_id} device={item} leftOut="Not restored" />
            ))}
            <Todo items={plan.replacement?.todo ?? []} />
          </>
        )}

        {step === 'result' && (
          <>
            {!job && <p className="muted">Starting…</p>}
            {result && (
              <p className="replace-outcome">
                {result.state === 'done'
                  ? 'The device has that configuration back.'
                  : 'Not everything could be restored. See below, then try again.'}
              </p>
            )}
            {job?.devices.map((item) => (
              <AppliedDevice key={item.device_id} device={item} running={running} leftOut="Not restored" />
            ))}
            {result && <Todo items={result.todo} />}
          </>
        )}
      </div>

      <div className="bulk-foot">
        {error && <p className="error">{error}</p>}
        <div className="form-row">
          {step === 'choose' && (
            <button
              className="button primary"
              disabled={busy || !snapshotId || !device?.online}
              onClick={() => void preview([])}
            >
              {busy ? 'Reading the device…' : 'Preview'}
            </button>
          )}
          {step === 'preview' && (
            <>
              <button className="button" disabled={busy} onClick={() => setStep('choose')}>Back</button>
              <button className="button primary" disabled={busy || !changeCount} onClick={() => void apply()}>
                Restore ({changeCount} change{changeCount === 1 ? '' : 's'})
              </button>
              {restartable && (
                <label className="toggle">
                  <input
                    type="checkbox"
                    checked={restart}
                    onChange={(event) => setRestart(event.target.checked)}
                  />
                  Restart it at the end if needed (its relays go to the power-on state)
                </label>
              )}
            </>
          )}
          {step === 'result' && !running && (
            <>
              <button className="button" onClick={onClose}>Done</button>
              {result && result.state !== 'done' && (
                <button className="button" disabled={busy} onClick={() => void preview(accept)}>Try again</button>
              )}
              {result && result.state !== 'done' && refused.length > 0 && (
                <button className="button" disabled={busy} onClick={() => void preview([...accept, ...refused])}>
                  Try again without what failed
                </button>
              )}
            </>
          )}
        </div>
      </div>
    </section>
  );
}
