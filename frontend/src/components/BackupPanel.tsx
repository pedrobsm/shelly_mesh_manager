/** Export everything the app knows, or load such a file (SPEC §9.5). */
import { useState } from 'react';
import type { BackupImported } from '../api';
import { api } from '../api';

type Props = {
  open: boolean;
  demo: boolean;
  onClose: () => void;
  onImported: (scanId: string | null) => void;
};

const plural = (count: number, word: string) => `${count} ${word}${count === 1 ? '' : 's'}`;

export default function BackupPanel({ open, demo, onClose, onImported }: Props) {
  const [credentials, setCredentials] = useState(false);
  const [file, setFile] = useState<File | null>(null);
  const [mode, setMode] = useState<'merge' | 'replace'>('merge');
  const [sure, setSure] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<BackupImported | null>(null);

  const load = async () => {
    if (!file) return;
    setBusy(true);
    setError(null);
    setDone(null);
    try {
      const result = await api.importBackup(file, mode);
      setDone(result);
      setSure(false);
      onImported(result.scan_id);
    } catch (exc) {
      setError((exc as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="bulk" hidden={!open} aria-label="Backup">
      <div className="panel-head">
        <h2>Backup {demo && <span className="pill pill-demo">demo</span>}</h2>
        <button className="button ghost" onClick={onClose} aria-label="Close">✕</button>
      </div>

      <div className="bulk-body">
        <div className="bulk-group">
          <h3>Export</h3>
          <p className="small">
            One file with your devices, their actions and saved configurations, the positions on the canvas and the
            address history.
          </p>
          <div className="notice">
            Saved configurations and actions are in it as they are. If you put a key or password in a script, a stored
            value or an action&rsquo;s URL, it is in the file too.
          </div>
          <label className="toggle">
            <input
              type="checkbox"
              checked={credentials}
              onChange={(event) => setCredentials(event.target.checked)}
            />
            Include the passwords of the devices
          </label>
          {credentials && (
            <p className="error">The file will hold these passwords in plain text. Keep it somewhere safe.</p>
          )}
          <div className="form-row">
            <a className="button primary" href={api.backupUrl(credentials)} download>
              Download backup
            </a>
          </div>
          <p className="muted small">
            The app also writes one by itself, once a day when something changed, to the folder <code>backups</code>{' '}
            next to its database. It keeps the last 7, without passwords.
          </p>
        </div>

        <div className="bulk-group">
          <h3>Import</h3>
          <p className="small">Loads a backup into this app. Nothing is sent to any device.</p>
          <input
            type="file"
            accept="application/json,.json"
            aria-label="Backup file"
            disabled={busy}
            onChange={(event) => {
              setFile(event.target.files?.[0] ?? null);
              setDone(null);
              setError(null);
            }}
          />
          <label className="replace-choice">
            <input type="radio" name="import-mode" checked={mode === 'merge'} onChange={() => setMode('merge')} />
            <span>
              <strong>Add what is missing</strong>
              <br />
              Devices and saved configurations this app does not have. What it knows already stays as it is.
            </span>
          </label>
          <label className="replace-choice">
            <input type="radio" name="import-mode" checked={mode === 'replace'} onChange={() => setMode('replace')} />
            <span>
              <strong>Replace everything</strong>
              <br />
              This app forgets what it has and takes over what is in the file. A copy is saved first. Stored passwords of
              devices that are in the file are kept when the file has none.
            </span>
          </label>
          {mode === 'replace' && (
            <label className="toggle">
              <input type="checkbox" checked={sure} onChange={(event) => setSure(event.target.checked)} />
              Yes, replace everything in this app
            </label>
          )}
          <div className="form-row">
            <button
              className="button primary"
              disabled={busy || !file || (mode === 'replace' && !sure)}
              onClick={() => void load()}
            >
              {busy ? 'Checking the file…' : 'Import'}
            </button>
          </div>
          {error && <p className="error">{error}</p>}
          {done && (
            <p className="replace-outcome">
              {done.mode === 'replace' ? 'Imported' : 'Added'} {plural(done.devices, 'device')},{' '}
              {plural(done.snapshots, 'saved configuration')} and {plural(done.credentials, 'password')}.{' '}
              {done.scan_id ? 'A scan is running now. ' : ''}
              <span className="muted small">What was here before is in backups/{done.saved}.</span>
            </p>
          )}
        </div>
      </div>
    </section>
  );
}
