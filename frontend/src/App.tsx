/** Phase 1 shell: toolbar + graph + drawer/popover, all read-only. */
import { useCallback, useEffect, useMemo, useState } from 'react';
import { api } from './api';
import type { Device, Graph, GraphEdge, GraphNode, LinkRepairs } from './api';
import GraphView, { type ViewOptions } from './graph/GraphView';
import DeviceDrawer from './components/DeviceDrawer';
import SlotEditor from './components/SlotEditor';
import EdgePopover from './components/EdgePopover';
import BulkConfig from './components/BulkConfig';
import ReplaceWizard from './components/ReplaceWizard';
import BackupPanel from './components/BackupPanel';
import RepairLinks from './components/RepairLinks';
import RestoreDevice from './components/RestoreDevice';
import Toolbar from './components/Toolbar';

const EMPTY_GRAPH: Graph = { nodes: [], edges: [] };
const NO_REPAIRS: LinkRepairs = { broken: [], suspicious: [], unknown: [] };
const POLL_MS = 700;

/** View toggles are per-browser preferences, so they live in localStorage. */
const OPTIONS_KEY = 'shelly-mesh-manager.view-options';
const DEFAULT_OPTIONS: ViewOptions = {
  showInactive: false,
  showExternal: true,
  showReplaced: false,
  search: '',
  routing: 'direct',
  labels: 'always',
  saveLayout: true,
};

function loadOptions(): ViewOptions {
  try {
    const stored = window.localStorage.getItem(OPTIONS_KEY);
    if (!stored) return DEFAULT_OPTIONS;
    // The search box always starts empty; everything else is remembered.
    return { ...DEFAULT_OPTIONS, ...(JSON.parse(stored) as Partial<ViewOptions>), search: '' };
  } catch {
    return DEFAULT_OPTIONS;
  }
}

export default function App() {
  const [graph, setGraph] = useState<Graph>(EMPTY_GRAPH);
  const [devices, setDevices] = useState<Record<string, Device>>({});
  const [demo, setDemo] = useState(false);
  const [options, setOptions] = useState<ViewOptions>(loadOptions);
  const [selectedNode, setSelectedNode] = useState<GraphNode | null>(null);
  const [selectedEdge, setSelectedEdge] = useState<GraphEdge | null>(null);
  const [editingSlot, setEditingSlot] = useState<string | null>(null);
  const [bulkOpen, setBulkOpen] = useState(false);
  const [repairs, setRepairs] = useState<LinkRepairs>(NO_REPAIRS);
  const [repairOpen, setRepairOpen] = useState(false);
  const [backupOpen, setBackupOpen] = useState(false);
  const [restoreOpen, setRestoreOpen] = useState(false);
  const [restoring, setRestoring] = useState<string | null>(null);
  const [replaceOpen, setReplaceOpen] = useState(false);
  // The device the wizard starts from when it is opened from its drawer.
  const [replacing, setReplacing] = useState<string | null>(null);
  const [scanning, setScanning] = useState(false);
  const [status, setStatus] = useState<string | null>(null);
  const [relayoutToken, setRelayoutToken] = useState(0);

  useEffect(() => {
    try {
      const { search: _search, ...persisted } = options;
      window.localStorage.setItem(OPTIONS_KEY, JSON.stringify(persisted));
    } catch {
      /* private mode / storage disabled */
    }
  }, [options]);

  const { showReplaced } = options;
  const refresh = useCallback(async () => {
    const [nextGraph, deviceList, nextRepairs] = await Promise.all([
      api.graph(showReplaced),
      api.devices(),
      api.linkRepairs(),
    ]);
    setGraph(nextGraph);
    setRepairs(nextRepairs);
    setDevices(Object.fromEntries(deviceList.map((device) => [device.id, device])));
  }, [showReplaced]);

  useEffect(() => {
    api
      .health()
      .then((health) => setDemo(health.demo))
      .catch(() => undefined);
    refresh().catch((exc: Error) => setStatus(exc.message));
  }, [refresh]);

  const runScan = useCallback(async (scope: 'full' | 'known', running?: string) => {
    setScanning(true);
    setStatus(scope === 'full' ? 'Full scan started…' : 'Re-reading known devices…');
    try {
      // An import starts one by itself; then there is only its end to wait for.
      const scanId = running ?? (await api.startScan(scope)).scan_id;
      for (;;) {
        await new Promise((resolve) => setTimeout(resolve, POLL_MS));
        const state = await api.scanStatus(scanId);
        if (state.status === 'running') {
          setStatus(`Scanning (${state.method})…`);
          continue;
        }
        if (state.status === 'error' && state.errors.length) {
          setStatus(state.errors[0]);
          break;
        }
        setStatus(
          `${state.status === 'error' ? 'Scan failed' : 'Scan done'} · ${state.found} devices` +
            (state.errors.length ? ` · ${state.errors.length} errors` : '') +
            state.notices.map((notice) => ` · ${notice}`).join(''),
        );
        break;
      }
      await refresh();
    } catch (exc) {
      setStatus((exc as Error).message);
    } finally {
      setScanning(false);
    }
  }, [refresh]);

  const nodeIndex = useMemo(
    () => Object.fromEntries(graph.nodes.map((node) => [node.id, node])),
    [graph],
  );

  const counts = useMemo(() => {
    // What a replaced device still says is history, not something to repair.
    const live = graph.edges.filter((edge) => !nodeIndex[edge.source]?.replaced);
    return {
      dangling: live.filter((edge) => edge.status === 'dangling').length,
      suspicious: repairs.suspicious.length,
      unparsed: live.filter((edge) => edge.status === 'unparsed').length,
    };
  }, [graph, nodeIndex, repairs]);

  // A replaced device takes part in nothing any more.
  const active = useMemo(
    () => Object.fromEntries(Object.entries(devices).filter(([, device]) => device.status === 'active')),
    [devices],
  );

  const deviceCount = graph.nodes.filter((node) => node.type === 'shelly' && !node.replaced).length;

  return (
    <div className="app">
      <Toolbar
        demo={demo}
        deviceCount={deviceCount}
        counts={counts}
        options={options}
        onOptions={(next) => setOptions((current) => ({ ...current, ...next }))}
        onScan={runScan}
        onBulk={() => setBulkOpen(true)}
        onReplace={() => {
          setReplacing(null);
          setReplaceOpen(true);
        }}
        onBackup={() => setBackupOpen(true)}
        onRepair={() => setRepairOpen(true)}
        onRelayout={() => setRelayoutToken((token) => token + 1)}
        scanning={scanning}
        status={status}
      />
      <main className="workspace">
        <GraphView
          graph={graph}
          devices={devices}
          options={options}
          relayoutToken={relayoutToken}
          onNodeClick={(node) => {
            setSelectedNode(node);
            setEditingSlot(null);
          }}
          onEdgeClick={setSelectedEdge}
          onPortClick={(slotId) => {
            setEditingSlot(slotId);
            setSelectedNode(null);
          }}
        />
        {editingSlot && (
          <SlotEditor
            slotId={editingSlot}
            devices={active}
            demo={demo}
            showInactive={options.showInactive}
            onShowInactive={() => setOptions((current) => ({ ...current, showInactive: true }))}
            onClose={() => setEditingSlot(null)}
            onSaved={() => void refresh()}
          />
        )}
        {selectedNode && (
          <DeviceDrawer
            node={selectedNode}
            devices={devices}
            onReplace={(deviceId) => {
              setReplacing(deviceId);
              setReplaceOpen(true);
              setSelectedNode(null);
            }}
            onRestore={(deviceId) => {
              setRestoring(deviceId);
              setRestoreOpen(true);
              setSelectedNode(null);
            }}
            onClose={() => setSelectedNode(null)}
            onChanged={() => void refresh()}
            onEditSlot={(slotId) => {
              setEditingSlot(slotId);
              setSelectedNode(null);
            }}
          />
        )}
        {selectedEdge && (
          <EdgePopover
            edge={selectedEdge}
            nodes={nodeIndex}
            onClose={() => setSelectedEdge(null)}
          />
        )}
        <Legend />
        {/* Stays mounted while closed: a running job and its Revert must survive. */}
        <BulkConfig
          open={bulkOpen}
          devices={active}
          demo={demo}
          onClose={() => setBulkOpen(false)}
          onApplied={() => void refresh()}
        />
        <RestoreDevice
          open={restoreOpen}
          device={devices[restoring ?? '']}
          demo={demo}
          onClose={() => setRestoreOpen(false)}
          onApplied={() => void refresh()}
        />
        <BackupPanel
          open={backupOpen}
          demo={demo}
          onClose={() => setBackupOpen(false)}
          onImported={(scanId) => {
            setSelectedNode(null);
            setSelectedEdge(null);
            setEditingSlot(null);
            void refresh();
            if (scanId) void runScan('full', scanId);
          }}
        />
        <RepairLinks
          open={repairOpen}
          repairs={repairs}
          demo={demo}
          onClose={() => setRepairOpen(false)}
          onChanged={refresh}
          onEditSlot={(slotId) => {
            setRepairOpen(false);
            setSelectedNode(null);
            setEditingSlot(slotId);
          }}
        />
        <ReplaceWizard
          open={replaceOpen}
          startWith={replacing}
          devices={devices}
          demo={demo}
          onClose={() => setReplaceOpen(false)}
          onApplied={() => void refresh()}
        />
      </main>
    </div>
  );
}

function Legend() {
  return (
    <div className="legend">
      <span>
        <i className="line ok" /> ok
      </span>
      <span>
        <i className="line disabled" /> disabled
      </span>
      <span>
        <i className="line dangling" /> dangling
      </span>
      <span>
        <i className="line unparsed" /> unparsed
      </span>
    </div>
  );
}
