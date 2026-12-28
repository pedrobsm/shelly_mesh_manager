/** Repair actions that call the wrong address (SPEC §9.4): list → preview → result. */
import { useCallback, useEffect, useState } from 'react';
import type { ConfigJob, ConfigPlan, LinkIssue, LinkRepairs } from '../api';
import { api } from '../api';
import { AppliedDevice, PlannedDevice, followJob } from './changes';

type Props = {
  open: boolean;
  repairs: LinkRepairs;
  demo: boolean;
  onClose: () => void;
  /** The list, the graph, or both have changed. */
  onChanged: () => Promise<void>;
  onEditSlot: (slotId: string) => void;
};

type Step = 'list' | 'preview' | 'result';

const STEPS: [Step, string][] = [
  ['list', '1. Actions'],
  ['preview', '2. Preview'],
  ['result', '3. Result'],
];

function Where({ issue }: { issue: LinkIssue }) {
  return (
    <>
      <strong>{issue.device_name || issue.device_id}</strong> · {issue.slot_label}
      {!issue.enabled && <span className="muted"> (disabled)</span>}
      <div className="mono small">{issue.raw_url}</div>
      <div className="muted small">
        {issue.reason}
        {!issue.online && '. This device is offline: its action can be changed once it is back.'}
      </div>
    </>
  );
}

export default function RepairLinks({ open, repairs, demo, onClose, onChanged, onEditSlot }: Props) {
  const [step, setStep] = useState<Step>('list');
  // url id → the device it should call. What the user unticked is stored as ''.
  const [choice, setChoice] = useState<Record<string, string>>({});
  const [plan, setPlan] = useState<ConfigPlan | null>(null);
  const [job, setJob] = useState<ConfigJob | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const running = busy && step === 'result';
  const { broken, suspicious, unknown } = repairs;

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

  // Opened again: look at the list as it is now, unless a job is still running.
  useEffect(() => {
    if (!open || running) return;
    setStep('list');
    setChoice({});
    void run(onChanged);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  // A broken link has one right answer, so it starts ticked; a suspicious one never does.
  const proposed = (issue: LinkIssue) =>
    issue.kind === 'broken' && issue.online ? issue.candidates[0]?.device_id ?? '' : '';
  const chosen = (issue: LinkIssue) => choice[issue.url_id] ?? proposed(issue);
  const selected = [...broken, ...suspicious].filter((issue) => issue.online && chosen(issue));
  const changeCount = plan?.devices.reduce((sum, device) => sum + device.changes.length, 0) ?? 0;

  const choose = (issue: LinkIssue, deviceId: string) =>
    setChoice((current) => ({ ...current, [issue.url_id]: deviceId }));

  const preview = () =>
    run(async () => {
      try {
        setPlan(
          await api.linkPlan(
            selected.map((issue) => ({ url_id: issue.url_id, target_device_id: chosen(issue) })),
          ),
        );
        setStep('preview');
      } catch (exc) {
        await onChanged();
        throw exc;
      }
    });

  const apply = () =>
    run(async () => {
      if (!plan) return;
      const { job_id: jobId } = await api.configApply(plan.plan_id, false);
      setJob(null);
      setStep('result');
      await followJob(jobId, setJob);
      await onChanged();
    });

  const keep = (issue: LinkIssue) =>
    run(async () => {
      await api.linkKeep(issue.url_id);
      await onChanged();
    });

  return (
    <section className="bulk" hidden={!open} aria-label="Repair links">
      <div className="panel-head">
        <h2>
          Repair links {demo && <span className="pill pill-demo">demo — nothing is sent</span>}
        </h2>
        <button className="button ghost" onClick={onClose} aria-label="Close">✕</button>
      </div>
      <ol className="bulk-steps">
        {STEPS.map(([key, label]) => (
          <li key={key} className={key === step ? 'current' : ''}>{label}</li>
        ))}
      </ol>

      <div className="bulk-body">
        {step === 'list' && (
          <>
            {!broken.length && !suspicious.length && !unknown.length && (
              <p className="muted">Every action calls a device that is where it should be.</p>
            )}
            {broken.length > 0 && (
              <div className="bulk-group">
                <h3>Broken: the device has another address now</h3>
                {broken.map((issue) => (
                  <label className="replace-choice" key={issue.url_id}>
                    <input
                      type="checkbox"
                      disabled={busy || !issue.online}
                      checked={Boolean(chosen(issue))}
                      onChange={(event) =>
                        choose(issue, event.target.checked ? issue.candidates[0].device_id : '')
                      }
                    />
                    <span>
                      <Where issue={issue} />
                      <div className="mono small">→ {issue.candidates[0].new_url}</div>
                    </span>
                  </label>
                ))}
              </div>
            )}
            {suspicious.length > 0 && (
              <div className="bulk-group">
                <h3>Suspicious: the address belongs to another device now</h3>
                <p className="muted small">
                  These actions reach a device, but perhaps not the one they were made for. Which one is meant?
                </p>
                {suspicious.map((issue) => (
                  <fieldset className="repair-item" key={issue.url_id} disabled={busy}>
                    <Where issue={issue} />
                    {issue.candidates.map((candidate) =>
                      candidate.current ? (
                        <div className="replace-choice" key={candidate.device_id}>
                          <button className="button" type="button" onClick={() => void keep(issue)}>
                            {candidate.name} is right
                          </button>
                          <span className="muted">Keep it as it is, and do not ask again.</span>
                        </div>
                      ) : (
                        <label className="replace-choice" key={candidate.device_id}>
                          <input
                            type="checkbox"
                            disabled={!issue.online || !candidate.new_url}
                            checked={chosen(issue) === candidate.device_id}
                            onChange={(event) =>
                              choose(issue, event.target.checked ? candidate.device_id : '')
                            }
                          />
                          <span>
                            {candidate.name} is meant
                            <div className={candidate.new_url ? 'mono small' : 'muted small'}>
                              {candidate.new_url ? `→ ${candidate.new_url}` : `Not possible: ${candidate.reason}`}
                            </div>
                          </span>
                        </label>
                      ),
                    )}
                  </fieldset>
                ))}
              </div>
            )}
            {unknown.length > 0 && (
              <div className="bulk-group">
                <h3>Unknown: there is no proposal for these</h3>
                {unknown.map((issue) => (
                  <div className="repair-item repair-row" key={issue.url_id}>
                    <div><Where issue={issue} /></div>
                    <button className="button" disabled={busy} onClick={() => onEditSlot(issue.slot_id)}>
                      Open action
                    </button>
                  </div>
                ))}
              </div>
            )}
          </>
        )}

        {step === 'preview' && plan && (
          <>
            <p className="muted small">Nothing has been written yet.</p>
            {plan.devices.map((device) => (
              <PlannedDevice key={device.device_id} device={device} leftOut="Not changed" />
            ))}
          </>
        )}

        {step === 'result' && (
          <>
            {!job && <p className="muted">Starting…</p>}
            {job?.devices.map((device) => (
              <AppliedDevice key={device.device_id} device={device} running={running} leftOut="Not changed" />
            ))}
          </>
        )}
      </div>

      <div className="bulk-foot">
        {error && <p className="error">{error}</p>}
        <div className="form-row">
          {step === 'list' && (
            <button className="button primary" disabled={busy || !selected.length} onClick={() => void preview()}>
              {busy ? 'Reading the devices…' : `Preview (${selected.length} selected)`}
            </button>
          )}
          {step === 'preview' && (
            <>
              <button className="button" disabled={busy} onClick={() => setStep('list')}>Back</button>
              <button className="button primary" disabled={busy || !changeCount} onClick={() => void apply()}>
                Repair ({changeCount} action{changeCount === 1 ? '' : 's'})
              </button>
            </>
          )}
          {step === 'result' && !running && (
            <button
              className="button"
              onClick={() => {
                setChoice({});
                setStep('list');
              }}
            >
              Done
            </button>
          )}
        </div>
      </div>
    </section>
  );
}
