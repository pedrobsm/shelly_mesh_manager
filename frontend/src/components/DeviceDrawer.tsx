/** Click a node -> all channels, all action slots with raw URLs, firmware (SPEC §1.4). */
import { useEffect, useState } from 'react';
import type { Device, DeviceDetail, DeviceReference, GraphNode } from '../api';
import { api } from '../api';

type Props = {
  node: GraphNode;
  devices: Record<string, Device>;
  /** Start replacing this device by another (SPEC §9.3). */
  onReplace: (deviceId: string) => void;
  /** Give this device one of its saved configurations back (SPEC §9.5). */
  onRestore: (deviceId: string) => void;
  onClose: () => void;
  onChanged: () => void;
  /** Open the slot editor on one of this device's action slots (SPEC §5.4). */
  onEditSlot: (slotId: string) => void;
};

export default function DeviceDrawer({
  node,
  devices,
  onReplace,
  onRestore,
  onClose,
  onChanged,
  onEditSlot,
}: Props) {
  const [device, setDevice] = useState<DeviceDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [username, setUsername] = useState('admin');
  const [password, setPassword] = useState('');
  const [saving, setSaving] = useState(false);
  const [rescanning, setRescanning] = useState(false);
  const [rescanNote, setRescanNote] = useState<string | null>(null);

  useEffect(() => {
    setDevice(null);
    setError(null);
    setRescanNote(null);
    if (node.type !== 'shelly') return;
    let cancelled = false;
    api
      .device(node.id)
      .then((detail) => {
        if (!cancelled) setDevice(detail);
      })
      .catch((exc: Error) => {
        if (!cancelled) setError(exc.message);
      });
    return () => {
      cancelled = true;
    };
  }, [node]);

  const rescan = async () => {
    setRescanning(true);
    setRescanNote(null);
    setError(null);
    try {
      const result = await api.rescanDevice(node.id);
      setDevice(await api.device(node.id));
      onChanged();
      setRescanNote(
        result.ok ? 'Re-scanned.' : `${result.error ?? 'failed'}${result.online ? '' : ' — offline'}`,
      );
    } catch (exc) {
      setError((exc as Error).message);
    } finally {
      setRescanning(false);
    }
  };

  const submitCredentials = async () => {
    setSaving(true);
    setError(null);
    try {
      await api.setCredentials(node.id, username, password);
      setDevice(await api.device(node.id));
      onChanged();
    } catch (exc) {
      setError((exc as Error).message);
      // Re-read even on failure: a rejected password leaves the form on screen.
      setDevice(await api.device(node.id).catch(() => device));
    } finally {
      setSaving(false);
    }
  };

  return (
    <aside className="drawer">
      <div className="panel-head">
        <h2>
          {node.label}
          {device?.auth_required && <span title="password protected"> 🔒</span>}
        </h2>
        <button className="button ghost" onClick={onClose}>
          ✕
        </button>
      </div>

      {node.type === 'shelly' && (
        <div className="form-row">
          <button className="button" onClick={rescan} disabled={rescanning}>
            {rescanning ? 'Re-scanning…' : 'Re-scan device'}
          </button>
          {device?.status === 'active' && (
            <button className="button" onClick={() => onReplace(node.id)}>
              Replace…
            </button>
          )}
          {device?.status === 'active' && device.online && device.snapshot_count > 0 && (
            <button
              className="button"
              onClick={() => onRestore(node.id)}
              title="Write one of its saved configurations back, for example after a factory reset"
            >
              Restore…
            </button>
          )}
          {rescanNote && <span className="muted small">{rescanNote}</span>}
        </div>
      )}

      {node.type !== 'shelly' && (
        <div className="section">
          <p className="muted">
            {node.type === 'unknown_shelly'
              ? 'This host answers Shelly-style URLs but is not in the inventory. Every edge into it is dangling.'
              : 'External target. Ports are grouped per webhook id or path.'}
          </p>
          <ul className="list">
            {node.inputs.map((port) => (
              <li key={port.id}>{port.label}</li>
            ))}
          </ul>
        </div>
      )}

      {error && <p className="error">{error}</p>}

      {device && (
        <>
          <dl className="kv">
            <dt>Model</dt>
            <dd>
              {device.model} · Gen {device.gen}
            </dd>
            <dt>IP</dt>
            <dd>
              {device.ip.includes(':') ? (
                'none; another device has it now'
              ) : (
                <a href={`http://${device.ip}`} target="_blank" rel="noreferrer">
                  {device.ip}
                </a>
              )}
            </dd>
            <dt>Firmware</dt>
            <dd>{device.fw_version ?? '—'}</dd>
            <dt>Profile</dt>
            <dd>{device.profile ?? '—'}</dd>
            <dt>State</dt>
            <dd>
              {device.status === 'replaced'
                ? `replaced by ${devices[device.replaced_by ?? '']?.ip ?? 'a removed device'}`
                : device.online ? 'online' : 'offline'}
            </dd>
            <dt>Last seen</dt>
            <dd>{device.last_seen}</dd>
            <dt>Snapshots</dt>
            <dd>
              {device.snapshot_count}
              {device.last_snapshot_at ? ` · latest ${device.last_snapshot_at}` : ''}
            </dd>
          </dl>

          {device.auth_required && (
            <div className="section">
              <h3>Credentials</h3>
              <p className="muted">
                {device.has_credentials
                  ? 'Credentials are stored for this device. Enter them again to replace them — ' +
                    'a password changed on the device rejects what is stored.'
                  : 'This device requires authentication to complete its inventory.'}
              </p>
              <div className="form-row">
                <input
                  value={username}
                  onChange={(event) => setUsername(event.target.value)}
                  placeholder="username"
                />
                <input
                  type="password"
                  value={password}
                  onChange={(event) => setPassword(event.target.value)}
                  placeholder="password"
                />
                <button className="button primary" onClick={submitCredentials} disabled={saving}>
                  {saving ? 'Saving…' : 'Save & re-probe'}
                </button>
              </div>
            </div>
          )}

          <div className="section">
            <h3>Channels ({device.channels.length})</h3>
            <ul className="list">
              {device.channels.map((channel) => (
                <li key={channel.id}>
                  <span className="mono">{channel.kind} {channel.idx}</span> · {channel.label}
                </li>
              ))}
              {device.channels.length === 0 && <li className="muted">no channels</li>}
            </ul>
          </div>

          <div className="section">
            <h3>Action slots ({device.slots.length})</h3>
            <p className="muted small">Click a slot to add, change or remove its URLs.</p>
            <ul className="list slots">
              {device.slots.map((slot) => (
                <li key={slot.id}>
                  <button
                    type="button"
                    className={`slot-button ${slot.enabled ? '' : 'muted'}`}
                    onClick={() => onEditSlot(slot.id)}
                    title="Edit this action"
                  >
                    <div className="slot-head">
                      <strong>{slot.label}</strong>
                      <span className={`tag ${slot.enabled ? 'tag-ok' : 'tag-disabled'}`}>
                        {slot.enabled ? 'enabled' : 'disabled'}
                      </span>
                    </div>
                    <div className="mono small">{slot.native_key}</div>
                    {slot.urls.length === 0 ? (
                      <div className="muted small">no URLs</div>
                    ) : (
                      slot.urls.map((url) => (
                        <code className="raw" key={url.id}>
                          {url.raw_url}
                        </code>
                      ))
                    )}
                  </button>
                </li>
              ))}
            </ul>
          </div>

          {!device.online && (
            <RemoveDevice
              key={device.id}
              device={device}
              onRemoved={() => {
                onChanged();
                onClose();
              }}
            />
          )}

          <details className="section">
            <summary>Raw device info</summary>
            <pre className="raw-block">{JSON.stringify(device.raw_info, null, 2)}</pre>
          </details>
        </>
      )}
    </aside>
  );
}

/** Forget a device that is gone (SPEC §9.1): says what goes and who still calls it. */
function RemoveDevice({ device, onRemoved }: { device: DeviceDetail; onRemoved: () => void }) {
  const [callers, setCallers] = useState<DeviceReference[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const run = async (task: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await task();
    } catch (exc) {
      setError((exc as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="section">
      <h3>Remove device</h3>
      {callers === null ? (
        <>
          <p className="muted small">
            This device is offline. If it is gone for good, the app can forget it.
          </p>
          <button
            className="button"
            disabled={busy}
            onClick={() => run(async () => setCallers(await api.references(device.id)))}
          >
            Remove…
          </button>
        </>
      ) : (
        <>
          <p className="small">
            This deletes the device&rsquo;s actions, position and stored password from this app, and
            its {device.snapshot_count} saved configuration{device.snapshot_count === 1 ? '' : 's'}.
            Without those, its settings can no longer be copied to a replacement. Nothing is sent to
            the device; if it comes back, a scan adds it as new.
          </p>
          {callers.length > 0 && (
            <>
              <p className="small">
                {callers.length === 1 ? 'One action still calls it' : `${callers.length} actions still call it`}{' '}
                and will show as broken (red):
              </p>
              <ul className="list callers">
                {callers.map((caller) => (
                  <li key={`${caller.slot_id} ${caller.raw_url}`}>
                    {caller.device_name ?? caller.device_id} · {caller.slot_label}
                    {caller.enabled ? '' : ' (disabled)'}
                  </li>
                ))}
              </ul>
            </>
          )}
          <div className="form-row">
            <button
              className="button danger"
              disabled={busy}
              onClick={() =>
                run(async () => {
                  await api.removeDevice(device.id);
                  onRemoved();
                })
              }
            >
              {busy ? 'Removing…' : 'Remove device'}
            </button>
            <button className="button" disabled={busy} onClick={() => setCallers(null)}>
              Cancel
            </button>
          </div>
        </>
      )}
      {error && <p className="error">{error}</p>}
    </div>
  );
}
