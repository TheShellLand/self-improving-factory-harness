// Opt-in source instrumentation, loaded before pi captures its raw stdout writer.
// The boundary is RPC JSONL emission in the pi process, before metadata encoding.
import { randomUUID } from 'node:crypto';

const originalWrite = process.stdout.write.bind(process.stdout);
const runId = randomUUID();
let sequence = 0;
process.stdout.write = function (chunk, encodingOrCallback, callback) {
  let wire = chunk;
  const sourceNs = process.hrtime.bigint().toString();
  try {
    const text = Buffer.isBuffer(chunk) ? chunk.toString('utf8') : String(chunk);
    const record = JSON.parse(text);
    if (record && typeof record === 'object' && typeof record.type === 'string') {
      if ('_smelt_source' in record || '_smelt_transport' in record) {
        throw new Error('Reserved SMELT source timing field');
      }
      record._smelt_source = { version: 1, run_id: runId, sequence: ++sequence, source_ns: sourceNs };
      wire = JSON.stringify(record) + '\n';
    }
  } catch (error) {
    // Nonprotocol output is preserved so the host can reject it normally.
    if (error.message === 'Reserved SMELT source timing field') throw error;
  }
  return originalWrite(wire, encodingOrCallback, callback);
};
