/** Scan button, search, view toggles, re-layout and the health badges (SPEC §3.7). */
import type { EdgeRouting, ViewOptions } from '../graph/GraphView';

type Props = {
  demo: boolean;
  deviceCount: number;
  counts: { dangling: number; suspicious: number; unparsed: number };
  options: ViewOptions;
  onOptions: (next: Partial<ViewOptions>) => void;
  onScan: (scope: 'full' | 'known') => void;
  onRelayout: () => void;
  onBulk: () => void;
  onReplace: () => void;
  onRepair: () => void;
  onBackup: () => void;
  scanning: boolean;
  status: string | null;
};

export default function Toolbar({
  demo,
  deviceCount,
  counts,
  options,
  onOptions,
  onScan,
  onRelayout,
  onBulk,
  onReplace,
  onRepair,
  onBackup,
  scanning,
  status,
}: Props) {
  return (
    <header className="toolbar">
      <div className="brand">
        <span className="brand-name">Shelly Mesh Manager</span>
        {demo && <span className="pill pill-demo">demo</span>}
      </div>

      <button
        className="button primary"
        onClick={() => onScan('full')}
        disabled={scanning}
        title="Look for devices on the network, then read them all"
      >
        {scanning ? 'Scanning…' : 'Full Scan'}
      </button>
      <button
        className="button"
        onClick={() => onScan('known')}
        disabled={scanning || deviceCount === 0}
        title="Re-read the devices already found, without looking for new ones"
      >
        Scan
      </button>
      <button className="button" onClick={onRelayout}>
        Re-layout
      </button>
      <button
        className="button"
        onClick={onBulk}
        disabled={deviceCount === 0}
        title="Set the same settings on many devices at once"
      >
        Bulk settings
      </button>
      <button
        className="button"
        onClick={onReplace}
        disabled={deviceCount < 2}
        title="Move the configuration of a device to the one that takes its place"
      >
        Replace device
      </button>
      <button className="button" onClick={onBackup} title="Save everything the app knows to a file, or load one">
        Backup
      </button>

      <input
        className="search"
        type="search"
        placeholder="Search name, IP, model, gen…"
        value={options.search}
        onChange={(event) => onOptions({ search: event.target.value })}
      />

      <label className="toggle">
        Edges
        <select
          className="select"
          value={options.routing}
          onChange={(event) => onOptions({ routing: event.target.value as EdgeRouting })}
        >
          <option value="direct">Direct</option>
          <option value="orthogonal">Orthogonal</option>
        </select>
      </label>

      <label className="toggle">
        <input
          type="checkbox"
          checked={options.showExternal}
          onChange={(event) => onOptions({ showExternal: event.target.checked })}
        />
        External nodes
      </label>
      <label className="toggle">
        <input
          type="checkbox"
          checked={options.showInactive}
          onChange={(event) => onOptions({ showInactive: event.target.checked })}
        />
        Show inactive actions
      </label>
      <label className="toggle" title="Devices that another one took the place of">
        <input
          type="checkbox"
          checked={options.showReplaced}
          onChange={(event) => onOptions({ showReplaced: event.target.checked })}
        />
        Show replaced devices
      </label>
      <label className="toggle" title="Show command labels only while the pointer is on an edge">
        <input
          type="checkbox"
          checked={options.labels === 'always'}
          onChange={(event) => onOptions({ labels: event.target.checked ? 'always' : 'hover' })}
        />
        Always show labels
      </label>
      <label className="toggle" title="Store node positions so they survive a restart">
        <input
          type="checkbox"
          checked={options.saveLayout}
          onChange={(event) => onOptions({ saveLayout: event.target.checked })}
        />
        Save positions
      </label>

      <div className="badges">
        <span className="pill">{deviceCount} devices</span>
        <button
          className={`pill ${counts.dangling ? 'pill-danger' : ''}`}
          onClick={onRepair}
          title="Actions that call an address nobody has: see and repair them"
        >
          {counts.dangling} dangling
        </button>
        {counts.suspicious > 0 && (
          <button
            className="pill pill-warn"
            onClick={onRepair}
            title="Actions whose address belongs to another device now"
          >
            {counts.suspicious} suspicious
          </button>
        )}
        <span className={`pill ${counts.unparsed ? 'pill-warn' : ''}`}>
          {counts.unparsed} unparsed
        </span>
      </div>

      {status && <span className="status">{status}</span>}
    </header>
  );
}
