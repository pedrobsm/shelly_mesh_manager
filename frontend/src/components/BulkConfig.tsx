/** Bulk base configuration (SPEC §8.3): devices → settings → preview → result. */
import { useCallback, useEffect, useMemo, useState } from 'react';
import type {
  ConfigCatalogue,
  ConfigChange,
  ConfigJob,
  ConfigJobDevice,
  ConfigPlan,
  ConfigSetting,
  ConfigTarget,
  ConfigValue,
  Device,
} from '../api';
import { api } from '../api';

type Props = {
  open: boolean;
  devices: Record<string, Device>;
  demo: boolean;
  onClose: () => void;
  onApplied: () => void;
};

type Step = 'devices' | 'settings' | 'preview' | 'result';

const STEPS: [Step, string][] = [
  ['devices', '1. Devices'],
  ['settings', '2. Settings'],
  ['preview', '3. Preview'],
  ['result', '4. Result'],
];
const POLL_MS = 600;

const GROUPS: [string, string][] = [
  ['relays', 'Relays'],
  ['location', 'Time zone and location'],
  ['mqtt', 'MQTT'],
];

const OPTION_LABELS: Record<string, string> = {
  off: 'Off',
  on: 'On',
  restore_last: 'Restore last state',
  follow_input: 'Follow the input',
};

const RESULT_LABELS: Record<ConfigChange['result'], string> = {
  pending: 'waiting',
  verified: 'done',
  sent: 'sent, cannot be checked',
  failed: 'failed',
  not_written: 'not written',
  unknown: 'unknown',
};

const STATE_LABELS: Record<ConfigJobDevice['state'], string> = {
  pending: 'waiting',
  running: 'working…',
  ok: 'done',
  partial: 'partly done',
  failed: 'failed',
  skipped: 'nothing to do',
};

const STATE_TAGS: Record<ConfigJobDevice['state'], string> = {
  pending: 'disabled',
  running: 'running',
  ok: 'ok',
  partial: 'partial',
  failed: 'failed',
  skipped: 'disabled',
};

function show(change: ConfigChange, value: ConfigValue): string {
  if (change.key === 'auto_on' || change.key === 'auto_off') return value ? `${value} s` : 'off';
  if (value === null || value === '') return '(none)';
  if (typeof value === 'boolean') return value ? 'yes' : 'no';
  return OPTION_LABELS[String(value)] ?? String(value);
}

const nameOf = (device: { name: string | null; device_id?: string; id?: string }) =>
  device.name || device.device_id || device.id || '';

export default function BulkConfig({ open, devices, demo, onClose, onApplied }: Props) {
  const [catalogue, setCatalogue] = useState<ConfigCatalogue | null>(null);
  const [step, setStep] = useState<Step>('devices');
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [filters, setFilters] = useState({ gen: '', model: '', online: 'online' });
  // A setting is changed only when its box is ticked, so "clear the name" and
  // "leave the name alone" are never the same thing.
  const [chosen, setChosen] = useState<Record<string, string>>({});
  const [excludedRelays, setExcludedRelays] = useState<Set<string>>(new Set());
  // Names by device id or channel id; only edited ones are sent.
  const [names, setNames] = useState<Record<string, string>>({});
  const [targets, setTargets] = useState<ConfigTarget[]>([]);
  const [plan, setPlan] = useState<ConfigPlan | null>(null);
  const [reverting, setReverting] = useState(false);
  const [restart, setRestart] = useState(false);
  const [job, setJob] = useState<ConfigJob | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open || catalogue) return;
    api
      .configSettings()
      .then(setCatalogue)
      .catch((exc: Error) => setError(exc.message));
  }, [open, catalogue]);

  const all = useMemo(
    () => Object.values(devices).sort((a, b) => nameOf(a).localeCompare(nameOf(b))),
    [devices],
  );
  const visible = all.filter(
    (device) =>
      (!filters.gen || String(device.gen) === filters.gen) &&
      (!filters.model || device.model === filters.model) &&
      (!filters.online || device.online === (filters.online === 'online')),
  );
  const picked = all.filter((device) => selected.has(device.id));
  const relays = picked.flatMap((device) =>
    device.channels
      .filter((channel) => channel.kind === 'relay')
      .map((channel) => ({ device, channel })),
  );
  const running = job?.status === 'running';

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

  const showPlan = useCallback((next: ConfigPlan, isRevert: boolean) => {
    setPlan(next);
    setReverting(isRevert);
    setRestart(false);
    setStep('preview');
  }, []);

  // --- step 2 → the request ---------------------------------------------------

  const parse = (setting: ConfigSetting, raw: string): ConfigValue => {
    if (setting.type === 'bool') return raw === 'true';
    if (setting.type !== 'number') return raw;
    if (raw.trim() === '' || Number.isNaN(Number(raw))) {
      throw new Error(`${setting.label} needs a number`);
    }
    return Number(raw);
  };

  const buildTargets = (): ConfigTarget[] => {
    const byScope = { device: {}, relay: {} } as Record<string, Record<string, ConfigValue>>;
    for (const setting of catalogue?.settings ?? []) {
      if (setting.key in chosen) byScope[setting.scope][setting.key] = parse(setting, chosen[setting.key]);
    }
    const next: ConfigTarget[] = [];
    const add = (target: ConfigTarget) => {
      if (Object.keys(target.values).length) next.push(target);
    };
    for (const device of picked) {
      const values = { ...byScope.device };
      if (device.id in names && names[device.id] !== (device.name ?? '')) values.name = names[device.id];
      add({ device_id: device.id, values });
      const own = relays.filter((entry) => entry.device.id === device.id);
      // Sent without a channel, so that the preview lists it as skipped.
      if (!own.length) add({ device_id: device.id, values: { ...byScope.relay } });
      for (const { channel } of own) {
        const relayValues = excludedRelays.has(channel.id) ? {} : { ...byScope.relay };
        if (channel.id in names && names[channel.id] !== (channel.name ?? '')) {
          relayValues.channel_name = names[channel.id];
        }
        add({ device_id: device.id, channel_id: channel.id, values: relayValues });
      }
    }
    return next;
  };

  const preview = () =>
    run(async () => {
      const next = buildTargets();
      if (!next.length) throw new Error('Choose at least one setting to change');
      setTargets(next);
      showPlan(await api.configPlan(next), false);
    });

  // --- step 3 → apply, step 4 → follow the job -----------------------------------

  const follow = async (jobId: string) => {
    for (;;) {
      const state = await api.configJob(jobId);
      setJob(state);
      if (state.status === 'done') return;
      await new Promise((resolve) => setTimeout(resolve, POLL_MS));
    }
  };

  const apply = () =>
    run(async () => {
      if (!plan) return;
      const { job_id: jobId } = await api.configApply(plan.plan_id, restart);
      setJob(null);
      setStep('result');
      await follow(jobId);
      onApplied();
    });

  const revert = () =>
    run(async () => {
      if (job) showPlan(await api.configRevert(job.job_id), true);
    });

  const unfinished = new Set(
    (job?.devices ?? [])
      .filter((device) => device.state === 'failed' || device.state === 'partial')
      .map((device) => device.device_id),
  );
  const retry = () =>
    run(async () => {
      const again = targets.filter((target) => unfinished.has(target.device_id));
      showPlan(await api.configPlan(again), false);
    });

  const startOver = () => {
    setStep('devices');
    setChosen({});
    setNames({});
    setTargets([]);
    setPlan(null);
    setJob(null);
    setError(null);
  };

  const changeCount = plan?.devices.reduce((sum, device) => sum + device.changes.length, 0) ?? 0;
  const restartable = plan?.devices.some((device) => device.needs_restart) ?? false;
  const mayRevert = job?.devices.some((device) =>
    device.changes.some((change) => change.result !== 'not_written'),
  );

  const toggle = (set: Set<string>, id: string, on: boolean) => {
    const next = new Set(set);
    if (on) next.add(id);
    else next.delete(id);
    return next;
  };

  const settingRow = (setting: ConfigSetting) => {
    const on = setting.key in chosen;
    const value = chosen[setting.key] ?? '';
    const update = (raw: string) => setChosen((current) => ({ ...current, [setting.key]: raw }));
    const initial = setting.type === 'enum' ? setting.options[0] : setting.type === 'bool' ? 'true' : '';
    return (
      <div className="bulk-setting" key={setting.key}>
        <label className="toggle">
          <input
            type="checkbox"
            checked={on}
            onChange={(event) => {
              if (event.target.checked) return update(initial);
              setChosen(({ [setting.key]: _dropped, ...rest }) => rest);
            }}
          />
          {setting.label}
          {setting.unit ? ` (${setting.unit})` : ''}
        </label>
        {setting.type === 'enum' || setting.type === 'bool' ? (
          <select
            aria-label={setting.label}
            value={on ? value : ''}
            disabled={!on}
            onChange={(event) => update(event.target.value)}
          >
            {!on && <option value="">leave as it is</option>}
            {(setting.type === 'bool' ? ['true', 'false'] : setting.options).map((option) => (
              <option key={option} value={option}>
                {setting.type === 'bool'
                  ? option === 'true' ? 'Yes' : 'No'
                  : OPTION_LABELS[option] ?? option}
              </option>
            ))}
          </select>
        ) : (
          <input
            aria-label={setting.label}
            type={setting.type === 'number' ? 'number' : setting.type === 'secret' ? 'password' : 'text'}
            step="any"
            autoComplete={setting.type === 'secret' ? 'new-password' : 'off'}
            list={setting.key === 'timezone' ? 'bulk-timezones' : undefined}
            value={value}
            disabled={!on}
            placeholder={on ? '' : 'leave as it is'}
            onChange={(event) => update(event.target.value)}
          />
        )}
        <span className="muted small">
          {setting.unit === 's' && 'Seconds; 0 switches the timer off.'}
          {setting.key === 'mqtt_server' && 'host or host:port'}
          {setting.key === 'mqtt_user' && 'Empty removes the user.'}
        </span>
      </div>
    );
  };

  return (
    <section className="bulk" hidden={!open} aria-label="Bulk settings">
      <div className="panel-head">
        <h2>
          Bulk settings {demo && <span className="pill pill-demo">demo — nothing is sent</span>}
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
            <div className="bulk-filters">
              <select
                aria-label="Generation"
                value={filters.gen}
                onChange={(event) => setFilters({ ...filters, gen: event.target.value })}
              >
                <option value="">All generations</option>
                {[...new Set(all.map((device) => device.gen))].sort().map((gen) => (
                  <option key={gen} value={gen}>Gen {gen}</option>
                ))}
              </select>
              <select
                aria-label="Model"
                value={filters.model}
                onChange={(event) => setFilters({ ...filters, model: event.target.value })}
              >
                <option value="">All models</option>
                {[...new Set(all.map((device) => device.model))].sort().map((model) => (
                  <option key={model}>{model}</option>
                ))}
              </select>
              <select
                aria-label="State"
                value={filters.online}
                onChange={(event) => setFilters({ ...filters, online: event.target.value })}
              >
                <option value="">Online and offline</option>
                <option value="online">Online</option>
                <option value="offline">Offline</option>
              </select>
              <span className="muted small">{selected.size} selected</span>
              {selected.size > 0 && (
                <button className="button" onClick={() => setSelected(new Set())}>Clear</button>
              )}
            </div>
            <table>
              <thead>
                <tr>
                  <th>
                    <input
                      type="checkbox"
                      aria-label="Select all shown"
                      checked={visible.length > 0 && visible.every((device) => selected.has(device.id))}
                      onChange={(event) =>
                        setSelected((current) =>
                          visible.reduce((set, device) => toggle(set, device.id, event.target.checked), current),
                        )
                      }
                    />
                  </th>
                  <th>Name</th>
                  <th>Address</th>
                  <th>Model</th>
                  <th>Gen</th>
                  <th>Relays</th>
                </tr>
              </thead>
              <tbody>
                {visible.map((device) => (
                  <tr key={device.id} className={device.online ? '' : 'offline'}>
                    <td>
                      <input
                        type="checkbox"
                        aria-label={nameOf(device)}
                        checked={selected.has(device.id)}
                        onChange={(event) =>
                          setSelected((current) => toggle(current, device.id, event.target.checked))
                        }
                      />
                    </td>
                    <td>{nameOf(device)}{device.online ? '' : ' (offline)'}</td>
                    <td className="mono">{device.ip}</td>
                    <td>{device.model}</td>
                    <td>{device.gen}</td>
                    <td>
                      {device.channels.filter((c) => c.kind === 'relay').map((c) => c.label).join(', ') || '—'}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            {visible.length === 0 && <p className="muted">No device matches these filters.</p>}
          </>
        )}

        {step === 'settings' && catalogue && (
          <>
            <p className="muted small">
              Tick what you want to change on the {picked.length} selected device
              {picked.length === 1 ? '' : 's'}. Everything else stays as it is.
            </p>
            {GROUPS.filter(([group]) => group !== 'relays' || relays.length > 0).map(([group, title]) => (
              <div className="bulk-group" key={group}>
                <h3>{title}</h3>
                {group === 'relays' && (
                  <div className="bulk-relays">
                    {relays.map(({ device, channel }) => (
                      <label className="toggle" key={channel.id}>
                        <input
                          type="checkbox"
                          checked={!excludedRelays.has(channel.id)}
                          onChange={(event) =>
                            setExcludedRelays((current) => toggle(current, channel.id, !event.target.checked))
                          }
                        />
                        {nameOf(device)} · {channel.label}
                      </label>
                    ))}
                  </div>
                )}
                {catalogue.settings
                  .filter((setting) => setting.group === group && !setting.individual)
                  .map(settingRow)}
              </div>
            ))}
            <div className="bulk-group">
              <h3>Names</h3>
              {picked.map((device) => (
                <div key={device.id}>
                  {[
                    { id: device.id, name: device.name, label: `${device.ip} · device` },
                    ...relays
                      .filter((entry) => entry.device.id === device.id)
                      .map(({ channel }) => ({
                        id: channel.id,
                        name: channel.name,
                        label: `${device.ip} · relay ${channel.idx}`,
                      })),
                  ].map((entry) => (
                    <div className="bulk-setting" key={entry.id}>
                      <span>{entry.label}</span>
                      <input
                        aria-label={`Name of ${entry.label}`}
                        value={names[entry.id] ?? entry.name ?? ''}
                        maxLength={64}
                        onChange={(event) =>
                          setNames((current) => ({ ...current, [entry.id]: event.target.value }))
                        }
                      />
                    </div>
                  ))}
                </div>
              ))}
            </div>
            <datalist id="bulk-timezones">
              {catalogue.timezones.map((zone) => <option key={zone} value={zone} />)}
            </datalist>
          </>
        )}

        {step === 'preview' && plan && (
          <>
            <p className="muted small">
              {reverting ? 'This puts the previous values back. ' : ''}
              Nothing has been written yet.
            </p>
            {plan.devices.map((device) => (
              <div className="bulk-device" key={device.device_id}>
                <div className="slot-head">
                  <strong>{nameOf(device)}</strong>
                  <span className="muted small">{device.ip} · Gen {device.gen}</span>
                </div>
                {device.error && <p className="error">Not included: {device.error}</p>}
                {device.changes.length > 0 && (
                  <table>
                    <tbody>
                      {device.changes.map((change) => (
                        <tr key={`${change.key}${change.channel_id}`}>
                          <td>{[change.channel_label, change.label].filter(Boolean).join(' · ')}</td>
                          <td>
                            {change.secret ? (
                              'new password'
                            ) : (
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
                {!device.error && !device.changes.length && !device.skipped.length && (
                  <p className="muted small">Nothing to change: the values are already set.</p>
                )}
                {device.skipped.length > 0 && (
                  <ul className="muted">
                    {device.skipped.map((item) => (
                      <li key={`${item.key}${item.channel_id}`}>
                        Skipped {[item.channel_label, item.label].filter(Boolean).join(' · ')}: {item.reason}
                      </li>
                    ))}
                  </ul>
                )}
                {device.warnings.map((warning) => (
                  <div className="notice" key={warning}>{warning}</div>
                ))}
              </div>
            ))}
          </>
        )}

        {step === 'result' && (
          <>
            {!job && <p className="muted">Starting…</p>}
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
                        <tr key={`${change.key}${change.channel_id}`}>
                          <td>{[change.channel_label, change.label].filter(Boolean).join(' · ')}</td>
                          <td>{change.secret ? 'new password' : show(change, change.to)}</td>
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
                  <p className="notice">Restart needed before the MQTT settings take effect.</p>
                )}
              </div>
            ))}
          </>
        )}
      </div>

      <div className="bulk-foot">
        {error && <p className="error">{error}</p>}
        <div className="form-row">
          {step === 'devices' && (
            <button className="button primary" disabled={!selected.size} onClick={() => setStep('settings')}>
              Next
            </button>
          )}
          {step === 'settings' && (
            <>
              <button className="button" onClick={() => setStep('devices')}>Back</button>
              <button className="button primary" disabled={busy || !catalogue} onClick={() => void preview()}>
                {busy ? 'Reading the devices…' : 'Preview'}
              </button>
            </>
          )}
          {step === 'preview' && plan && (
            <>
              <button
                className="button"
                disabled={busy}
                onClick={() => setStep(reverting ? 'result' : 'settings')}
              >
                Back
              </button>
              <button className="button primary" disabled={busy || !changeCount} onClick={() => void apply()}>
                Apply {changeCount} change{changeCount === 1 ? '' : 's'}
              </button>
              {restartable && (
                <label className="toggle">
                  <input
                    type="checkbox"
                    checked={restart}
                    onChange={(event) => setRestart(event.target.checked)}
                  />
                  Restart the devices that need it (their relays go to the power-on state)
                </label>
              )}
            </>
          )}
          {step === 'result' && (
            <>
              <button className="button" disabled={busy || running} onClick={startOver}>New change</button>
              {!running && !reverting && unfinished.size > 0 && (
                <button className="button" disabled={busy} onClick={() => void retry()}>Retry failed</button>
              )}
              {!running && mayRevert && (
                <button className="button" disabled={busy} onClick={() => void revert()}>Revert</button>
              )}
              {!running && job && (
                <span className="muted small">Revert works until this page is reloaded.</span>
              )}
            </>
          )}
        </div>
      </div>
    </section>
  );
}
