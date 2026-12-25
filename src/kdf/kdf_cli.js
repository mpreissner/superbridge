#!/usr/bin/env node
// Sidecar: reads one JSON line {data_hex, salt_hex, iterations} from argv[2]
// (a single JSON string), calls the extracted real KDF (service.js module
// 999558), prints {key_hex: ...} to stdout.
const kdfMod = require('./mod999558_wrapped.js');
const kdfExports = {};
kdfMod({}, kdfExports);
const kdf = kdfExports.default;

const input = JSON.parse(process.argv[2]);
const data = Buffer.from(input.data_hex, 'hex');
const salt = Buffer.from(input.salt_hex, 'hex');
const iterations = input.iterations;
const out = kdf(data, salt, iterations);
process.stdout.write(JSON.stringify({key_hex: Buffer.from(out).toString('hex')}));
