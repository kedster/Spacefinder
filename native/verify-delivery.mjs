// Disposable SpaceFinder V2 receiver for the upgrade check. No persistent store.
import {createHash, verify} from 'node:crypto';
import {readFileSync} from 'node:fs';
import {deepStrictEqual, ok} from 'node:assert/strict';

const bytes = value => Buffer.from(value, 'base64');
const decode = value => JSON.parse(bytes(value));
const digest = value => createHash('sha256').update(JSON.stringify(value)).digest('hex');
const fields = {name:'text', extension:'text', category:'text', size:'integer',
  modified:'timestamp', accessed:'timestamp', system_file:'boolean'};

function convert(field, {type, value}) {
  ok(Object.hasOwn(fields, field) && fields[field] === type, 'unexpected field or type');
  if (field === 'size') {
    ok(typeof value === 'string' && /^(0|[1-9][0-9]*)$/.test(value), 'invalid size');
    value = Number(value);
    ok(Number.isSafeInteger(value) && value >= 0, 'unsafe size');
  } else if (field === 'system_file') {
    ok(typeof value === 'boolean', 'invalid system_file');
  } else {
    ok(typeof value === 'string' && value.length > 0, 'invalid text');
    if (type === 'timestamp') ok(new Date(value).toISOString() === value, 'invalid timestamp');
  }
  return {type, value};
}

function receive({packet, publicKey, scopeId}) {
  const raw = bytes(packet.payload);
  ok(verify(null, raw, publicKey, bytes(packet.signature)), 'bad signature');
  const delivery = JSON.parse(raw);
  const manifest = decode(delivery.manifest);
  ok(manifest.producer === 'spacefinder' && manifest.scopeId === scopeId &&
     manifest.profile === 'approved-metadata-v2' && manifest.coverage.complete === true,
     'unexpected source or profile');
  const {manifestDigest, ...body} = manifest;
  ok(manifestDigest === digest(body) && delivery.binding.manifestDigest === manifestDigest,
     'manifest digest mismatch');
  const records = new Map();
  let ordinal = 0;
  ok(delivery.pages.length === manifest.pageDigests.length, 'missing page');
  for (const [index, data] of delivery.pages.entries()) {
    const {pageDigest, ...page} = decode(data);
    ok(pageDigest === digest(page) && pageDigest === manifest.pageDigests[index] &&
       page.pageIndex === index && page.snapshotId === manifest.snapshotId, 'invalid page');
    for (const event of page.events) {
      const {recordId, fieldId, evidenceId} = event;
      ok(event.op === 'upsert' && event.ordinal === ordinal++, 'invalid event sequence');
      ok(evidenceId === digest([scopeId, recordId, fieldId]), 'evidence ID mismatch');
      if (!records.has(recordId)) records.set(recordId, Object.create(null));
      const row = records.get(recordId);
      ok(!Object.hasOwn(row, fieldId), 'duplicate field');
      row[fieldId] = {evidenceId, ...convert(fieldId, event.value)};
    }
  }
  ok(records.size === manifest.coverage.eligibleRecords && ordinal === manifest.eventCount,
     'incomplete delivery');
  for (const row of records.values()) deepStrictEqual(Object.keys(row).sort(), Object.keys(fields).sort());
  for (const key of Object.keys(fields)) {
    deepStrictEqual(manifest.coverage.approvedFields[key],
      {eligible:records.size, emitted:records.size, tombstoned:0});
  }
  return Object.fromEntries(records);
}

try {
  process.stdout.write(JSON.stringify(receive(JSON.parse(readFileSync(0)))));
} catch (error) {
  console.error('SpaceFinder V2 readback failed:', error.code === 'ERR_ASSERTION'
    ? error.message.split('\n')[0] : 'invalid delivery');
  process.exitCode = 1;
}
