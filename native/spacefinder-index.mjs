// Owner-local receiver. Verify the signed summary and the immutable SQLite
// projection before publishing a receipt. Never read a producer catalog here.
import { createHash, verify } from 'node:crypto';
import { createReadStream, existsSync, lstatSync, readFileSync, realpathSync } from 'node:fs';
import { join } from 'node:path';

function requireValid(ok) {
  if (!ok) throw new Error('Invalid SpaceFinder delivery');
}

const integer = x => Number.isSafeInteger(x) && x >= 0;
const hex = x => typeof x === 'string' && /^[a-f0-9]{64}$/.test(x);
let cached;

async function verifyWindows(inbox, data, spec) {
  requireValid(hex(data.digest) && integer(data.bytes) && data.bytes > 0 &&
    integer(data.count) && data.count >= 3 && data.counts.coverage === 3 &&
    Object.values(data.counts).every(integer) &&
    Object.values(data.counts).reduce((n,v)=>n+v,0) === data.count);
  for (const key of ['System','Application','Processes']) {
    const row = data.coverage[key];
    requireValid(row.channel === key && ['ready','stale','partial','unavailable'].includes(row.state) &&
      Number.isFinite(Date.parse(row.observed_at)) && row.retention_hours === 24);
  }
  for (const [key,type] of Object.entries(data.fields)) requireValid(spec.fields[key] === type);
  const path = join(inbox, 'windows-' + data.digest + '.sqlite');
  const stamp = () => {
    const stat = lstatSync(path, {bigint:true});
    requireValid(stat.isFile() && realpathSync.native(path) === path && Number(stat.size) === data.bytes &&
      stat.mtimeNs.toString() === data.modifiedNs);
    return stat.ino;
  };
  const before = stamp();
  const hash = createHash('sha256');
  for await (const chunk of createReadStream(path, {highWaterMark:4194304})) hash.update(chunk);
  requireValid(hash.digest('hex') === data.digest && stamp() === before);
}

export async function acceptIndex(config, current, save) {
  const {root, indexBinding: binding, sources: {spacefinder: spec}} = config;
  const inbox = join(root, 'inbox');
  const packet = JSON.parse(readFileSync(join(inbox, 'spacefinder-index.json')));
  const bytes = Buffer.from(packet.payload, 'base64');
  requireValid(current() && verify(null, bytes, binding.publicKey, Buffer.from(packet.signature, 'base64')));
  const data = JSON.parse(bytes);
  const {digest, revision, snapshotId, generation, observedAt, expiresAt, catalogs} = data;
  const until = Date.parse(expiresAt);
  requireValid(data.profile === 'spacefinder-index-v3' && data.profile === spec.version &&
    data.scopeId === binding.scopeId && integer(generation) && generation > 0 &&
    hex(digest) && hex(revision) && /^[0-9a-f]{32}$/.test(snapshotId) &&
    Date.parse(observedAt) <= Date.now() && until <= Date.parse(observedAt) + 900000 &&
    Date.now() < until && integer(data.bytes) && data.bytes > 0);
  requireValid(JSON.stringify(Object.keys(catalogs).sort()) === JSON.stringify([...binding.catalogs].sort()));
  requireValid(JSON.stringify(data.attributes ?? {}) === JSON.stringify(binding.attributes ?? {}));
  for (const [alias, definitions] of Object.entries(data.attributes ?? {})) {
    requireValid(Object.hasOwn(catalogs, alias));
    for (const [key,type] of Object.entries(definitions)) requireValid(spec.fields[key] === type);
  }
  let count = 0;
  for (const c of Object.values(catalogs)) {
    requireValid([c.files, c.folders, c.skipped, c.links].every(integer) && Number.isFinite(Date.parse(c.scanned)));
    count += c.files + c.folders;
  }
  requireValid(integer(count) && count > 0 && count === data.eligible);
  requireValid(!!data.windows === (binding.windows === true));
  let graph = digest;
  if (data.windows) {
    await verifyWindows(inbox, data.windows, spec);
    graph = createHash('sha256').update(digest + ':' + data.windows.digest).digest('hex');
  }
  const watermark = join(root, 'spacefinder-index.generation.json');
  if (existsSync(watermark)) {
    const last = JSON.parse(readFileSync(watermark));
    requireValid(generation > last.generation || (generation === last.generation &&
      digest === last.digest && revision === last.revision && snapshotId === last.snapshotId &&
      graph === (last.graph ?? last.digest) && Date.parse(observedAt) >= Date.parse(last.observedAt)));
  }
  const path = join(inbox, 'spacefinder-' + digest + '.sqlite');
  const stamp = () => {
    const stat = lstatSync(path, {bigint:true});
    requireValid(stat.isFile() && realpathSync.native(path) === path && Number(stat.size) === data.bytes &&
      stat.mtimeNs.toString() === data.modifiedNs);
    return [path,stat.ino,stat.mtimeNs,stat.ctimeNs].join(':');
  };
  const before = stamp();
  if (cached !== before) {
    const hash = createHash('sha256');
    for await (const chunk of createReadStream(path, {highWaterMark:4194304})) hash.update(chunk);
    requireValid(hash.digest('hex') === digest && stamp() === before);
    cached = before;
  }
  requireValid(current() && Date.now() < until);
  save(watermark, {generation, digest, graph, revision, snapshotId, observedAt});
  const version = data.windows ? graph : revision;
  return {state:'ready', until, count, catalogs, bytes:data.bytes, modifiedNs:data.modifiedNs,
    fileDigest:digest, fileRevision:revision, fileSnapshot:snapshotId, windows:data.windows,
    receipt:{observed_revision:version, applied_revision:version, observed_at:observedAt,
      applied_at:new Date().toISOString(), field_registry_version:spec.version,
      snapshot_id:data.windows ? graph.slice(0,32) : snapshotId, graph_digest:graph}};
}
