// UNIFI board (feature 040) — UniFi devices from the unifi snapshot (011 data). Where the instance
// runs its own wifi, the snapshot also has `wifi`: traffic, clients and ports (167).

import { createBoard, formatUptime, labeledFields } from '../boards.js';
import { severityColor } from '../kit.js';

export const mbps = (bps) => (bps == null ? '' : (bps / 1e6).toFixed(1));

export function uplinkText(link) {
  if (!link) return '';
  const port = link.port ? ` : ${link.port}` : '';
  return `${link.wired ? '' : 'mesh: '}${link.to}${port}`;
}

function wifiRow(device) {
  const busy = (band) => {
    const radio = device.radios.find((r) => r.band === band);
    return radio?.busy_pct ?? '';
  };
  return {
    identity: device.name,
    site: device.site,
    address: device.address ?? '',
    reach: device.online ? 'reachable' : 'unreachable',
    clients: device.clients ?? '',
    down: mbps(device.down_bps),
    up: mbps(device.up_bps),
    busy2: busy('2.4'),
    busy5: busy('5'),
    uplink: uplinkText(device.uplink),
    version: device.version ?? '',
    uptime: formatUptime(device.uptime_seconds),
  };
}

export async function mount(host, ctx) {
  return createBoard(host, ctx, {
    source: { kind: 'snapshot', url: '/snapshots/unifi.json' },
    columns: [
      { key: 'identity', label: 'device', width: '24ch' },
      { key: 'site', label: 'site', width: '10ch' },
      { key: 'reach', label: 'state', width: '12ch', color: severityColor },
      { key: 'clients', label: 'clients', width: '8ch', align: 'right' },
      { key: 'down', label: 'Mbps ↓', width: '8ch', align: 'right' },
      { key: 'up', label: 'Mbps ↑', width: '8ch', align: 'right' },
      { key: 'busy2', label: '2.4G busy%', width: '10ch', align: 'right' },
      { key: 'busy5', label: '5G busy%', width: '9ch', align: 'right' },
      { key: 'uplink', label: 'switch : port', width: '26ch' },
      { key: 'address', label: 'address', width: '15ch' },
      { key: 'version', label: 'version', width: '12ch' },
      { key: 'uptime', label: 'uptime', width: '9ch', align: 'right' },
    ],
    rows: (data) => data.wifi?.map(wifiRow) ?? data.devices.map((device) => ({
      identity: device.identity ?? device.address,
      address: device.address ?? '',
      reach: device.reachability,
      version: device.version ?? '',
      uptime: formatUptime(device.uptime_seconds),
    })),
    counts: (data) => {
      const reachable = `${data.counts.reachable}/${data.counts.total} reachable`;
      if (!data.wifi) return reachable;
      const clients = data.wifi.reduce((sum, device) => sum + (device.clients ?? 0), 0);
      return `${reachable}, ${clients} wifi clients`;
    },
    contextFor: ({ row, columns }) => ({
      subject: `device ${row.identity}`,
      elementText: labeledFields(row, columns),
    }),
  });
}
