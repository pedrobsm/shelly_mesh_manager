/** Replace a device by another of its generation or a newer one (SPEC §9.3): devices → address → preview → result. */
import { useCallback, useEffect, useMemo, useState } from 'react';
import type {
  AddressChoice,
  ConfigJob,
  ConfigPlan,
  ConfigSkipped,
  Device,
  ReplacementRecord,
  ReplacementState,
  ReplaceRequest,
  SnapshotInfo,
} from '../api';
import { api } from '../api';
import { RESULT_LABELS, STATE_LABELS, STATE_TAGS, followJob, nameOf, show } from './changes';

type Props = {
  open: boolean;
  /** The device to replace, when opened from its drawer. */
  startWith: string | null;
  devices: Record<string, Device>;
  demo: boolean;
  onClose: () => void;
  onApplied: () => void;
};

type Step = 'devices' | 'address' | 'preview' | 'result';

const STEPS: [Step, string][] = [
  ['devices', '1. Devices'],
  ['address', '2. Address'],
  ['preview', '3. Preview'],
  ['result', '4. Result'],
];

const RECORD_LABELS: Record<ReplacementState, string> = {
  running: 'running…',
  done: 'done',
  partial: 'partly done',
  failed: 'not finished',
  rolled_back: 'rolled back',
};

const family = (gen: number) => (gen < 2 ? 1 : 2);
const when = (iso: string) => new Date(iso).toLocaleString();

/** Fresh out of the box: no name of its own and nothing that it does. */
const isNew = (device: Device) => !device.name && !device.slots.some((slot) => slot.enabled);

/** Why `device` cannot take the place of `old`; null when it can. */
function unfit(device: Device, old: Device): string | null {
  if (!device.online) return 'offline';
  return family(device.gen) < family(old.gen) ? 'an older generation' : null;
}

function Skipped({ items }: { items: ConfigSkipped[] }) {
  if (!items.length) return null;
  return (
    <>
      <p className="small replace-title">Not copied</p>
      <ul className="muted">
        {items.map((item) => (
          <li key={item.key}>
            {[item.channel_label, item.label].filter(Boolean).join(' · ')}: {item.reason}
          </li>
        ))}
      </ul>
    </>
  );
}

function Todo({ items }: { items: string[] }) {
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

export default function ReplaceWizard({ open, startWith, devices, demo, onClose, onApplied }: Props) {
  const [step, setStep] = useState<Step>('devices');
  const [oldId, setOldId] = useState('');
  const [newId, setNewId] = useState('');
  const [snapshots, setSnapshots] = useState<SnapshotInfo[]>([]);
  const [snapshotId, setSnapshotId] = useState('');
  const [address, setAddress] = useState<AddressChoice | null>(null);
  const [mqttPass, setMqttPass] = useState('');
  const [accept, setAccept] = useState<string[]>([]);
  const [history, setHistory] = useState<ReplacementRecord[]>([]);
  const [plan, setPlan] = useState<ConfigPlan | null>(null);
  const [overwrite, setOverwrite] = useState(false);
  const [restart, setRestart] = useState(false);
  const [job, setJob] = useState<ConfigJob | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const running = busy && step === 'result';
  const old: Device | undefined = devices[oldId];
  const fresh: Device | undefined = devices[newId];
  const snapshot = snapshots.find((item) => item.id === snapshotId);
  // Gen1 to Gen2/3: settings, actions and URLs are translated instead of copied.
  const crossing = Boolean(old && fresh && family(old.gen) < family(fresh.gen));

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

  const startOver = useCallback((first: string) => {
    setStep('devices');
    setOldId(first);
    setNewId('');
    setAddress(null);
    setMqttPass('');
    setAccept([]);
    setPlan(null);
    setJob(null);
    setError(null);
  }, []);

  // Opened from a device's drawer: start with it, unless a job is still running.
  useEffect(() => {
    if (open && startWith && !running) startOver(startWith);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, startWith]);

  useEffect(() => {
    if (!open || step !== 'devices') return;
    api.replacements().then(setHistory).catch((exc: Error) => setError(exc.message));
  }, [open, step]);

  useEffect(() => {
    setSnapshots([]);
    setSnapshotId('');
    if (!oldId) return;
    let cancelled = false;
    api
      .snapshots(oldId)
      .then((found) => {
        if (cancelled) return;
        setSnapshots(found);
        setSnapshotId(found[0]?.id ?? '');
      })
      .catch((exc: Error) => !cancelled && setError(exc.message));
    return () => {
      cancelled = true;
    };
  }, [oldId]);

  const all = useMemo(
    () => Object.values(devices).sort((a, b) => nameOf(a).localeCompare(nameOf(b))),
    [devices],
  );
  // What broke is usually offline, and what replaces it is usually new.
  const sources = [...all].sort((a, b) => Number(a.online) - Number(b.online));
  const candidates = old
    ? all
        .filter((device) => device.id !== old.id && device.status === 'active')
        .map((device) => ({ device, reason: unfit(device, old), fresh: isNew(device) }))
        .sort(
          (a, b) =>
            Number(Boolean(a.reason)) - Number(Boolean(b.reason)) || Number(b.fresh) - Number(a.fresh),
        )
    : [];

  // --- plan, apply, follow -------------------------------------------------------

  const showPlan = (next: ConfigPlan) => {
    setPlan(next);
    setOverwrite(false);
    setRestart(false);
    setStep('preview');
  };

  const preview = (leaveOut: string[] = accept) =>
    run(async () => {
      if (!address) return;
      const request: ReplaceRequest = { old_id: oldId, new_id: newId, address, accept: leaveOut };
      if (snapshotId) request.snapshot_id = snapshotId;
      if (mqttPass) request.mqtt_pass = mqttPass;
      setAccept(leaveOut);
      showPlan(await api.replacePlan(request));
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

  const rollBack = (id: string) => run(async () => showPlan(await api.replacementRollback(id)));

  const info = plan?.replacement;
  const undoing = info?.kind === 'rollback';
  const changeCount = plan?.devices.reduce((sum, device) => sum + device.changes.length, 0) ?? 0;
  const restartable = plan?.devices.some((device) => device.needs_restart) ?? false;
  const result = job?.status === 'done' ? job.replacement : null;
  const target = job?.devices.find((device) => device.device_id === result?.new_id);
  const refused = (target?.changes ?? [])
    .filter((change) => change.result === 'failed' && !['mode', 'address'].includes(change.key))
    .map((change) => change.key);
  const unfinished = result?.kind === 'replace' && result.state !== 'done';

  const outcome = () => {
    if (!result) return null;
    const oldName = result.old_name || result.old_id;
    const newName = target?.name && target.name !== oldName ? target.name : target?.ip ?? result.new_id;
    if (result.kind === 'rollback') {
      return result.state === 'rolled_back'
        ? `The new device has its own configuration back, and ${oldName} is a normal device again.`
        : 'Not everything could be put back. See below, then roll back again.';
    }
    if (result.state === 'done') return `${oldName} is replaced by ${newName}.`;
    if (result.state === 'partial') {
      return `${oldName} is replaced by ${newName}, but not every action that calls it could be changed.`;
    }
    return `${oldName} is not replaced. No other device was changed.`;
  };

  return (
    <section className="bulk" hidden={!open} aria-label="Replace device">
      <div className="panel-head">
        <h2>
          {undoing ? 'Roll back a replacement' : 'Replace device'}{' '}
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
        {step === 'devices' && (
          <>
            <div className="bulk-group">
              <h3>The device that is replaced</h3>
              <div className="bulk-setting">
                <span>Old device</span>
                <select
                  aria-label="Old device"
                  value={oldId}
                  onChange={(event) => {
                    setOldId(event.target.value);
                    setNewId('');
                    setAccept([]);
                  }}
                >
                  <option value="">Choose…</option>
                  {sources.map((device) => (
                    <option key={device.id} value={device.id}>
                      {nameOf(device)} · {device.model}
                      {device.status === 'replaced' ? ' (replaced)' : device.online ? '' : ' (offline)'}
                    </option>
                  ))}
                </select>
                <span className="muted small">It does not have to answer: its saved configuration is used.</span>
              </div>
              {snapshots.length > 1 && (
                <div className="bulk-setting">
                  <span>Saved configuration</span>
                  <select
                    aria-label="Saved configuration"
                    value={snapshotId}
                    onChange={(event) => setSnapshotId(event.target.value)}
                  >
                    {snapshots.map((item, index) => (
                      <option key={item.id} value={item.id}>
                        {when(item.taken_at)}{index === 0 ? ' (latest)' : ''}{item.mode ? ` · ${item.mode}` : ''}
                      </option>
                    ))}
                  </select>
                  <span className="muted small">
                    {snapshot?.summary.length
                      ? `Different in the next one: ${snapshot.summary.slice(0, 4).join(', ')}` +
                        (snapshot.summary.length > 4 ? ` and ${snapshot.summary.length - 4} more` : '')
                      : ''}
                  </span>
                </div>
              )}
              {old && !snapshots.length && !error && (
                <p className="muted small">Looking for its saved configuration…</p>
              )}
            </div>

            {old && (
              <div className="bulk-group">
                <h3>The device that takes its place</h3>
                <table>
                  <thead>
                    <tr>
                      <th aria-label="Choose" />
                      <th>Name</th>
                      <th>Address</th>
                      <th>Model</th>
                      <th>Gen</th>
                    </tr>
                  </thead>
                  <tbody>
                    {candidates.map(({ device, reason, fresh: isFresh }) => (
                      <tr key={device.id} className={reason ? 'offline' : ''}>
                        <td>
                          <input
                            type="radio"
                            name="new-device"
                            aria-label={nameOf(device)}
                            disabled={Boolean(reason)}
                            checked={newId === device.id}
                            onChange={() => {
                              setNewId(device.id);
                              setAccept([]);
                            }}
                          />
                        </td>
                        <td>
                          {nameOf(device)} {isFresh && !reason && <span className="tag tag-new">new</span>}
                          {reason && ` (${reason})`}
                        </td>
                        <td className="mono">{device.ip}</td>
                        <td>{device.model}</td>
                        <td>{device.gen}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                <p className="muted small">
                  Not in the list? Put it on the Wi-Fi with the Shelly app first, then run a full scan.
                </p>
              </div>
            )}

            {history.length > 0 && (
              <div className="bulk-group">
                <h3>Earlier replacements</h3>
                <table>
                  <tbody>
                    {history.map((item) => (
                      <tr key={item.id}>
                        <td>{when(item.started_at)}</td>
                        <td>
                          {item.old_name || item.old_id}
                          <div className="muted small">{item.old_id} → {item.new_id}</div>
                        </td>
                        <td>{RECORD_LABELS[item.state]}</td>
                        <td>
                          {item.can_roll_back && (
                            <button className="button" disabled={busy} onClick={() => void rollBack(item.id)}>
                              Roll back…
                            </button>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </>
        )}

        {step === 'address' && old && fresh && (
          <>
            <div className="bulk-group">
              <h3>Which address should {nameOf(fresh)} have?</h3>
              <label className={`replace-choice ${snapshot?.static_ip ? '' : 'muted'}`}>
                <input
                  type="radio"
                  name="address"
                  disabled={!snapshot?.static_ip}
                  checked={address === 'takeover'}
                  onChange={() => setAddress('takeover')}
                />
                <span>
                  <strong>
                    The old device&rsquo;s address{snapshot?.static_ip ? ` (${snapshot.static_ip})` : ''}
                  </strong>
                  <br />
                  {snapshot?.static_ip
                    ? `No other device has to change${crossing ? '' : ', and Home Assistant finds it where it was'}. The old device must be unplugged.`
                    : 'Not possible: the old device got its address from the router. Reserve that address for the new device there instead.'}
                </span>
              </label>
              <label className="replace-choice">
                <input
                  type="radio"
                  name="address"
                  checked={address === 'keep'}
                  onChange={() => setAddress('keep')}
                />
                <span>
                  <strong>Its own address ({fresh.ip})</strong>
                  <br />
                  The actions of your other Shelly devices that call the old address are changed to this one.
                </span>
              </label>
            </div>
            {crossing && (
              <div className="notice">
                The new device is of a newer generation. Its settings, actions and schedules are translated; the
                preview lists everything that has no counterpart.
              </div>
            )}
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
                  Only if the old device uses MQTT with a user: a device never tells its password.
                </span>
              </div>
            </div>
          </>
        )}

        {step === 'preview' && plan && (
          <>
            <p className="muted small">
              {undoing ? 'This puts everything back as it was before the replacement. ' : ''}
              Nothing has been written yet.
            </p>
            {plan.devices.map((device) => (
              <div className="bulk-device" key={device.device_id}>
                <div className="slot-head">
                  <strong>{nameOf(device)}</strong>
                  <span className="muted small">
                    {device.device_id === info?.new_id ? 'the new device' : 'calls the old device'} · {device.ip}
                  </span>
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
                          <td>{[change.channel_label, change.label].filter(Boolean).join(' · ')}</td>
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
                {!device.error && !device.changes.length && (
                  <p className="muted small">Nothing to change.</p>
                )}
                <Skipped items={device.skipped} />
              </div>
            ))}
            <Todo items={info?.todo ?? []} />
          </>
        )}

        {step === 'result' && (
          <>
            {!job && <p className="muted">Starting…</p>}
            {result && <p className="replace-outcome">{outcome()}</p>}
            {job?.devices.map((device) => (
              <div className="bulk-device" key={device.device_id}>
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
                          <td>{[change.channel_label, change.label].filter(Boolean).join(' · ')}</td>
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
                <Skipped items={device.skipped} />
              </div>
            ))}
            {result && result.kind === 'replace' && result.state !== 'failed' && <Todo items={result.todo} />}
          </>
        )}
      </div>

      <div className="bulk-foot">
        {error && <p className="error">{error}</p>}
        <div className="form-row">
          {step === 'devices' && (
            <button
              className="button primary"
              disabled={busy || !old || !fresh || !snapshotId}
              onClick={() => {
                const possible = Boolean(snapshot?.static_ip);
                if (address === 'takeover' && !possible) setAddress(null);
                // A device that is gone leaves its address free, and then nothing else has to change.
                if (address === null && possible && !old?.online) setAddress('takeover');
                setStep('address');
              }}
            >
              Next
            </button>
          )}
          {step === 'address' && (
            <>
              <button className="button" disabled={busy} onClick={() => setStep('devices')}>Back</button>
              <button className="button primary" disabled={busy || !address} onClick={() => void preview()}>
                {busy ? 'Reading the devices…' : 'Preview'}
              </button>
            </>
          )}
          {step === 'preview' && plan && (
            <>
              <button
                className="button"
                disabled={busy}
                onClick={() => setStep(undoing || !fresh ? 'devices' : 'address')}
              >
                Back
              </button>
              <button
                className="button primary"
                disabled={busy || (info?.overwrites && !undoing && !overwrite)}
                onClick={() => void apply()}
              >
                {undoing ? 'Roll back' : 'Replace'} ({changeCount} change{changeCount === 1 ? '' : 's'})
              </button>
              {info?.overwrites && !undoing && (
                <label className="toggle">
                  <input
                    type="checkbox"
                    checked={overwrite}
                    onChange={(event) => setOverwrite(event.target.checked)}
                  />
                  The new device is already in use: overwrite its settings and actions
                </label>
              )}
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
              <button className="button" disabled={busy} onClick={() => startOver('')}>Done</button>
              {unfinished && (
                <button className="button" disabled={busy} onClick={() => void preview()}>Try again</button>
              )}
              {unfinished && refused.length > 0 && (
                <button
                  className="button"
                  disabled={busy}
                  onClick={() => void preview([...accept, ...refused])}
                >
                  Try again without what failed
                </button>
              )}
              {result?.id && result.state !== 'rolled_back' && (
                <button className="button" disabled={busy} onClick={() => void rollBack(result.id!)}>
                  Roll back…
                </button>
              )}
            </>
          )}
        </div>
      </div>
    </section>
  );
}
