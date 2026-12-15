// Plain-English names for check keys. Shared by the panel and the Rovo actions so both say the
// same thing. Keys look like reach:web1->db1, mtu:web1->db1, bgp:leaf3~spine1, rib:leaf1~10.1.3.0/24

const SUBNETS = { '10.1.1.0/24': 'web1', '10.1.2.0/24': 'db1', '10.1.3.0/24': 'noc1' };

export function label(check) {
  const [kind, rest = ''] = String(check).split(/:(.*)/s);
  if (kind === 'reach') {
    const [a, b] = rest.split('->');
    return `${a} can reach ${b}`;
  }
  if (kind === 'mtu') {
    const [a, b] = rest.split('->');
    return `full-size packets from ${a} to ${b}`;
  }
  if (kind === 'bgp') {
    const [r, p] = rest.split('~');
    return `BGP session ${r} to ${p}`;
  }
  if (kind === 'rib') {
    const [r, prefix] = rest.split('~');
    const host = SUBNETS[prefix];
    return `${r} route to ${prefix}${host ? ` (${host})` : ''}`;
  }
  return String(check);
}

export function show(kind, value) {
  if (value === null || value === undefined) return 'missing';
  if (value === true) return kind === 'mtu' ? 'passes' : 'yes';
  if (value === false) return kind === 'mtu' ? 'dropped' : 'no';
  if (kind === 'rib') return `${value} path${value === 1 ? '' : 's'}`;
  return String(value);
}

export function describeChange(d) {
  const kind = String(d.check).split(':')[0];
  return `${label(d.check)}: ${show(kind, d.before)} → ${show(kind, d.after)}`;
}
